"""Unit tests for bakar.bsp_detect.detect_bsp_from_yaml.

Pins the rules that classify a kas YAML as NXP, TI, generic, or
unknown for the BYO ``bakar build my.yml`` flow. Order: machine
prefix wins, then repos block names, then a generic fallback for
parseable YAMLs that have at least one of those anchors.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml

import bakar.worktree
from bakar.bsp_detect import (
    detect_bsp_from_yaml,
    detect_kas_workspace,
    is_bbsetup_workspace,
    is_meta_avocado_yaml,
    machine_from_stack,
    machine_from_yaml,
)
from bakar.kas_wrapper import meta_avocado_pin_text, meta_avocado_wrapper_text
from bakar.worktree import (
    _origin_repo_name,
    linked_worktree_at,
    linked_worktree_of,
    meta_avocado_checkout,
    meta_avocado_worktree,
)

pytestmark = pytest.mark.unit


def _write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "kas.yml"
    path.write_text(body, encoding="utf-8")
    return path


def test_machine_imx_classifies_as_nxp(tmp_path: Path) -> None:
    p = _write(tmp_path, "machine: imx95-var-dart\nrepos: {}\n")
    assert detect_bsp_from_yaml(p) == "nxp"


def test_machine_imx8mp_classifies_as_nxp(tmp_path: Path) -> None:
    p = _write(tmp_path, "machine: imx8mp-var-dart\nrepos: {}\n")
    assert detect_bsp_from_yaml(p) == "nxp"


def test_machine_am62x_classifies_as_ti(tmp_path: Path) -> None:
    p = _write(tmp_path, "machine: am62x-var-som\nrepos: {}\n")
    assert detect_bsp_from_yaml(p) == "ti"


def test_machine_k3_classifies_as_ti(tmp_path: Path) -> None:
    p = _write(tmp_path, "machine: k3-am625-evm\nrepos: {}\n")
    assert detect_bsp_from_yaml(p) == "ti"


def test_repos_meta_imx_classifies_as_nxp_when_machine_missing(tmp_path: Path) -> None:
    body = "repos:\n  meta-imx:\n    path: sources/meta-imx\n"
    p = _write(tmp_path, body)
    assert detect_bsp_from_yaml(p) == "nxp"


def test_repos_meta_freescale_classifies_as_nxp(tmp_path: Path) -> None:
    body = "repos:\n  meta-freescale:\n    path: sources/meta-freescale\n"
    p = _write(tmp_path, body)
    assert detect_bsp_from_yaml(p) == "nxp"


def test_repos_meta_ti_bsp_classifies_as_ti(tmp_path: Path) -> None:
    body = "repos:\n  meta-ti-bsp:\n    path: sources/meta-ti-bsp\n"
    p = _write(tmp_path, body)
    assert detect_bsp_from_yaml(p) == "ti"


def test_repos_meta_arago_classifies_as_ti(tmp_path: Path) -> None:
    body = "repos:\n  meta-arago:\n    path: sources/meta-arago\n"
    p = _write(tmp_path, body)
    assert detect_bsp_from_yaml(p) == "ti"


def test_machine_takes_precedence_over_repos(tmp_path: Path) -> None:
    """Machine prefix wins even when the repos block points the other way."""
    body = "machine: imx95-var-dart\nrepos:\n  meta-ti-bsp:\n    path: sources/meta-ti-bsp\n"
    p = _write(tmp_path, body)
    assert detect_bsp_from_yaml(p) == "nxp"


def test_machine_qemuarm64_classifies_as_generic(tmp_path: Path) -> None:
    """A non-NXP/TI machine string falls through to the generic bucket."""
    p = _write(tmp_path, "machine: qemuarm64\n")
    assert detect_bsp_from_yaml(p) == "generic"


def test_poky_meta_arm_classifies_as_generic(tmp_path: Path) -> None:
    """A poky + meta-arm kas YAML with no NXP/TI markers is generic."""
    body = "machine: qemuarm64\nrepos:\n  poky:\n    path: sources/poky\n  meta-arm:\n    path: sources/meta-arm\n"
    p = _write(tmp_path, body)
    assert detect_bsp_from_yaml(p) == "generic"


def test_repos_only_with_generic_layer_classifies_as_generic(tmp_path: Path) -> None:
    body = "repos:\n  poky:\n    path: sources/poky\n"
    p = _write(tmp_path, body)
    assert detect_bsp_from_yaml(p) == "generic"


def test_empty_yaml_returns_unknown(tmp_path: Path) -> None:
    """An empty YAML has neither machine nor repos - reject."""
    p = _write(tmp_path, "")
    assert detect_bsp_from_yaml(p) == "unknown"


def test_yaml_without_machine_or_repos_returns_unknown(tmp_path: Path) -> None:
    """A YAML carrying only header/distro is too sparse to be a build."""
    p = _write(tmp_path, "header:\n  version: 21\ndistro: poky\n")
    assert detect_bsp_from_yaml(p) == "unknown"


def test_garbage_yaml_returns_unknown(tmp_path: Path) -> None:
    p = _write(tmp_path, "this is: not: valid:\n: yaml: at all:\n")
    assert detect_bsp_from_yaml(p) == "unknown"


def test_include_only_yaml_classifies_as_generic(tmp_path: Path) -> None:
    """An include-only wrapper (header.includes + local_conf_header) is a
    valid kas config - the standard way to layer a tweak on a base YAML."""
    (tmp_path / "base.yml").write_text("header:\n  version: 21\nmachine: qemux86-64\n", encoding="utf-8")
    body = (
        "header:\n  version: 21\n  includes:\n    - base.yml\n"
        'local_conf_header:\n  inject: |\n    PNBLACKLIST[m4-native] = "test"\n'
    )
    p = _write(tmp_path, body)
    assert detect_bsp_from_yaml(p) == "generic"


def test_include_wrapper_inherits_nxp_family(tmp_path: Path) -> None:
    """A wrapper over an NXP YAML must classify as nxp so the family overlay
    (ACCEPT_FSL_EULA etc.) is layered, not the generic one."""
    (tmp_path / "base.yml").write_text("header:\n  version: 21\nmachine: imx8mp-var-dart\n", encoding="utf-8")
    body = "header:\n  version: 21\n  includes:\n    - base.yml\n"
    p = _write(tmp_path, body)
    assert detect_bsp_from_yaml(p) == "nxp"


def test_include_wrapper_with_missing_base_classifies_as_generic(tmp_path: Path) -> None:
    """A dangling include still classifies generic; kas reports the missing
    file with its own clearer error at build time."""
    body = "header:\n  version: 21\n  includes:\n    - does-not-exist.yml\n"
    p = _write(tmp_path, body)
    assert detect_bsp_from_yaml(p) == "generic"


def test_include_cycle_terminates_as_generic(tmp_path: Path) -> None:
    """Mutually-including YAMLs must terminate via the depth cap."""
    (tmp_path / "a.yml").write_text("header:\n  version: 21\n  includes:\n    - b.yml\n", encoding="utf-8")
    (tmp_path / "b.yml").write_text("header:\n  version: 21\n  includes:\n    - a.yml\n", encoding="utf-8")
    assert detect_bsp_from_yaml(tmp_path / "a.yml") == "generic"


def test_empty_includes_list_returns_unknown(tmp_path: Path) -> None:
    """header.includes: [] carries no build anchors - still rejected."""
    p = _write(tmp_path, "header:\n  version: 21\n  includes: []\n")
    assert detect_bsp_from_yaml(p) == "unknown"


def test_missing_file_returns_unknown(tmp_path: Path) -> None:
    assert detect_bsp_from_yaml(tmp_path / "does-not-exist.yml") == "unknown"


def test_real_nxp_example_classifies_as_nxp() -> None:
    """Smoke-test the shipped example."""
    repo_root = Path(__file__).resolve().parent.parent
    example = repo_root / "examples" / "kas-imx95-var-dart.yml"
    assert example.is_file(), f"missing fixture: {example}"
    assert detect_bsp_from_yaml(example) == "nxp"


def test_real_ti_example_classifies_as_ti() -> None:
    """Smoke-test the shipped example."""
    repo_root = Path(__file__).resolve().parent.parent
    example = repo_root / "examples" / "kas-am62x-var-som.yml"
    assert example.is_file(), f"missing fixture: {example}"
    assert detect_bsp_from_yaml(example) == "ti"


# ---------------------------------------------------------------------------
# is_meta_avocado_yaml
# ---------------------------------------------------------------------------


def test_meta_avocado_yaml_detected_when_in_path(tmp_path: Path) -> None:
    repo = tmp_path / "sources" / "meta-avocado" / "kas" / "machine"
    repo.mkdir(parents=True)
    p = repo / "qemux86-64.yml"
    p.write_text("machine: avocado-qemux86-64\n")
    assert is_meta_avocado_yaml(p) is True


def test_meta_avocado_yaml_not_detected_for_generic_yaml(tmp_path: Path) -> None:
    p = tmp_path / "build" / "kas.yml"
    p.parent.mkdir(parents=True)
    p.write_text("machine: qemuarm64\n")
    assert is_meta_avocado_yaml(p) is False


def test_meta_avocado_yaml_not_detected_for_nxp_yaml(tmp_path: Path) -> None:
    repo = tmp_path / "nxp" / "sources" / "meta-imx"
    repo.mkdir(parents=True)
    p = tmp_path / "nxp" / "kas-nxp.yml"
    p.write_text("machine: imx95-var-dart\n")
    assert is_meta_avocado_yaml(p) is False


# ---------------------------------------------------------------------------
# detect_kas_workspace
# ---------------------------------------------------------------------------


def test_detect_kas_workspace_returns_meta_avocado_parent(tmp_path: Path) -> None:
    """For a YAML inside meta-avocado, the workspace is the meta-avocado parent."""
    sources = tmp_path / "sources"
    repo = sources / "meta-avocado" / "kas" / "machine"
    repo.mkdir(parents=True)
    p = repo / "qemux86-64.yml"
    p.write_text("machine: avocado-qemux86-64\n")
    assert detect_kas_workspace(p) == sources


def test_detect_kas_workspace_returns_yaml_parent_for_plain_generic(tmp_path: Path) -> None:
    """For a non-meta-avocado YAML, the workspace is the YAML's parent."""
    build = tmp_path / "mybuild"
    build.mkdir()
    p = build / "kas.yml"
    p.write_text("machine: qemuarm64\n")
    assert detect_kas_workspace(p) == build


def test_detect_kas_workspace_generated_yaml_finds_bakar_toml_root(tmp_path: Path) -> None:
    """A generated build YAML outside meta-avocado resolves to the .bakar.toml root."""
    root = tmp_path / "sources"
    build = root / "build-qemux86-64"
    build.mkdir(parents=True)
    (root / ".bakar.toml").write_text("[build]\n")
    p = build / "avocado-bakar.yml"
    p.write_text("machine: avocado-qemux86-64\n")
    assert detect_kas_workspace(p) == root


def test_detect_kas_workspace_generated_yaml_finds_meta_avocado_sibling_root(tmp_path: Path) -> None:
    """Without a .bakar.toml, a meta-avocado/ sibling marks the workspace root."""
    root = tmp_path / "sources"
    (root / "meta-avocado").mkdir(parents=True)
    build = root / "build-x"
    build.mkdir()
    p = build / "foo.yml"
    p.write_text("machine: qemuarm64\n")
    assert detect_kas_workspace(p) == root


# ---------------------------------------------------------------------------
# is_bbsetup_workspace
# ---------------------------------------------------------------------------


_VALID_BBSETUP_CONFIG: dict = {
    "type": "registry",
    "name": "oe-nodistro-wrynose",
    "data": {
        "sources": {
            "openembedded-core": {
                "git-remote": {"uri": "https://git.openembedded.org/openembedded-core", "branch": "wrynose"}
            }
        }
    },
    "bitbake-config": {
        "name": "nodistro",
        "bb-layers": ["openembedded-core/meta"],
    },
}


def _make_bbsetup_workspace(root: Path, *, config: object | str, with_env: bool = True) -> Path:
    """Build a bitbake-setup workspace under ``root`` and return ``root``.

    ``config`` is dumped to ``config/config-upstream.json`` as JSON when a
    dict/list, or written verbatim when a raw string (for malformed-JSON
    cases). ``with_env`` toggles the ``build/init-build-env`` sentinel.
    """
    (root / "config").mkdir(parents=True)
    cfg_path = root / "config" / "config-upstream.json"
    if isinstance(config, str):
        cfg_path.write_text(config, encoding="utf-8")
    else:
        cfg_path.write_text(json.dumps(config), encoding="utf-8")
    if with_env:
        (root / "build").mkdir(parents=True)
        (root / "build" / "init-build-env").write_text("", encoding="utf-8")
    return root


def test_bbsetup_fully_initialized_workspace_returns_true(tmp_path: Path) -> None:
    ws = _make_bbsetup_workspace(tmp_path / "ws", config=_VALID_BBSETUP_CONFIG)
    assert is_bbsetup_workspace(ws) is True


def test_bbsetup_missing_init_build_env_returns_false(tmp_path: Path) -> None:
    ws = _make_bbsetup_workspace(tmp_path / "ws", config=_VALID_BBSETUP_CONFIG, with_env=False)
    assert is_bbsetup_workspace(ws) is False


def test_bbsetup_malformed_json_returns_false_without_raising(tmp_path: Path) -> None:
    ws = _make_bbsetup_workspace(tmp_path / "ws", config="{not valid json")
    assert is_bbsetup_workspace(ws) is False


def test_bbsetup_valid_json_missing_data_returns_false(tmp_path: Path) -> None:
    config = {"bitbake-config": _VALID_BBSETUP_CONFIG["bitbake-config"]}
    ws = _make_bbsetup_workspace(tmp_path / "ws", config=config)
    assert is_bbsetup_workspace(ws) is False


def test_bbsetup_valid_json_missing_bitbake_config_returns_false(tmp_path: Path) -> None:
    config = {"data": _VALID_BBSETUP_CONFIG["data"]}
    ws = _make_bbsetup_workspace(tmp_path / "ws", config=config)
    assert is_bbsetup_workspace(ws) is False


def test_machine_from_yaml_reads_top_level_key(tmp_path: Path) -> None:
    p = _write(tmp_path, "machine: avocado-qemuarm64\nrepos: {}\n")
    assert machine_from_yaml(p) == "avocado-qemuarm64"


def test_machine_from_yaml_strips_whitespace(tmp_path: Path) -> None:
    p = _write(tmp_path, 'machine: "  qemux86-64  "\n')
    assert machine_from_yaml(p) == "qemux86-64"


def test_machine_from_yaml_absent_returns_none(tmp_path: Path) -> None:
    p = _write(tmp_path, "repos:\n  poky:\n    path: sources/poky\n")
    assert machine_from_yaml(p) is None


def test_machine_from_yaml_follows_includes_last_wins(tmp_path: Path) -> None:
    (tmp_path / "base-a.yml").write_text("machine: first\n", encoding="utf-8")
    (tmp_path / "base-b.yml").write_text("machine: second\n", encoding="utf-8")
    entry = tmp_path / "entry.yml"
    entry.write_text("header:\n  includes:\n    - base-a.yml\n    - base-b.yml\n", encoding="utf-8")
    assert machine_from_yaml(entry) == "second"


def test_machine_from_yaml_top_level_wins_over_includes(tmp_path: Path) -> None:
    (tmp_path / "base.yml").write_text("machine: from-include\n", encoding="utf-8")
    entry = tmp_path / "entry.yml"
    entry.write_text("machine: from-entry\nheader:\n  includes:\n    - base.yml\n", encoding="utf-8")
    assert machine_from_yaml(entry) == "from-entry"


def test_machine_from_yaml_missing_file_returns_none(tmp_path: Path) -> None:
    assert machine_from_yaml(tmp_path / "nope.yml") is None


def test_machine_from_yaml_follows_a_cross_repo_include(tmp_path: Path) -> None:
    """A ``{repo, file}`` include carries the machine just as a string one does.

    An entry YAML in one repo can only reach a config in another through this
    form - kas refuses to concatenate across repositories - so skipping it
    leaves the machine unresolved and the deploy paths pointing at
    ``images/generic``, a directory no build writes.
    """
    meta = tmp_path / "meta-avocado"
    (meta / "kas").mkdir(parents=True)
    (meta / "kas" / "machine.yml").write_text("machine: avocado-qemuarm64\n", encoding="utf-8")
    private = tmp_path / "meta-avocado-cve"
    private.mkdir()
    entry = private / "entry.yml"
    entry.write_text(
        "header:\n"
        "  includes:\n"
        "    - repo: meta-avocado\n"
        "      file: kas/machine.yml\n"
        "repos:\n"
        "  meta-avocado:\n"
        "    path: meta-avocado\n",
        encoding="utf-8",
    )

    assert machine_from_yaml(entry) == "avocado-qemuarm64"


def test_machine_from_yaml_ignores_a_cross_repo_include_it_cannot_place(
    tmp_path: Path,
) -> None:
    """An unresolvable ``{repo, file}`` include is skipped, not guessed at.

    Returning None lets the caller fall back to the family default, which is
    the documented contract; inventing a path would point the artifacts at a
    directory that does not exist and report it as the machine.
    """
    entry = tmp_path / "entry.yml"
    entry.write_text(
        "header:\n  includes:\n    - repo: nowhere\n      file: kas/machine.yml\n",
        encoding="utf-8",
    )

    assert machine_from_yaml(entry) is None


def test_machine_from_yaml_unparseable_returns_none(tmp_path: Path) -> None:
    p = _write(tmp_path, "machine: [unterminated\n")
    assert machine_from_yaml(p) is None


# --- linked worktree recognition -------------------------------------------


def _fake_worktree(tmp_path: Path, gitdir_line: str, commondir: str | None, name: str = "wt") -> Path:
    wt = tmp_path / name
    wt.mkdir()
    admin = tmp_path / f"{name}-admin"
    admin.mkdir()
    if commondir is not None:
        (admin / "commondir").write_text(commondir + "\n")
    (wt / ".git").write_text(gitdir_line.replace("ADMIN", str(admin)) + "\n")
    return wt


def test_worktree_recognized_by_all_entry_points(meta_avocado_worktree_layout) -> None:
    lay = meta_avocado_worktree_layout
    for found in (
        linked_worktree_at(lay.worktree),
        linked_worktree_of(lay.kas_yaml),
        meta_avocado_worktree(lay.kas_yaml),
    ):
        assert found is not None
        assert found.main_checkout == lay.main.resolve()
        assert found.checkout == lay.worktree.resolve()


def test_worktree_none_for_main_checkout_and_plain_dir(meta_avocado_worktree_layout, tmp_path: Path) -> None:
    lay = meta_avocado_worktree_layout
    assert linked_worktree_at(lay.main) is None
    assert linked_worktree_of(lay.main / "kas" / "machine" / "m.yml") is None
    plain = tmp_path / "plain"
    plain.mkdir()
    assert linked_worktree_at(plain) is None


def test_worktree_relative_gitdir_still_recognized(meta_avocado_worktree_layout) -> None:
    lay = meta_avocado_worktree_layout
    text = (lay.worktree / ".git").read_text()
    admin = Path(text.split("gitdir:", 1)[1].strip())
    rel = os.path.relpath(admin, lay.worktree)
    (lay.worktree / ".git").write_text(f"gitdir: {rel}\n")
    found = linked_worktree_at(lay.worktree)
    assert found is not None
    assert found.main_checkout == lay.main.resolve()


def test_worktree_submodule_shape_is_none(tmp_path: Path) -> None:
    wt = _fake_worktree(tmp_path, "gitdir: ADMIN", None)
    assert linked_worktree_at(wt) is None


def test_worktree_malformed_git_file_is_none(tmp_path: Path) -> None:
    wt = tmp_path / "bad"
    wt.mkdir()
    (wt / ".git").write_bytes(b"\xff\xfe not a gitdir\n")
    assert linked_worktree_at(wt) is None
    (wt / ".git").write_text("")
    assert linked_worktree_at(wt) is None
    (wt / ".git").write_text("nonsense\n")
    assert linked_worktree_at(wt) is None


def test_worktree_bare_main_repository_is_none(tmp_path: Path) -> None:
    bare = tmp_path / "meta-avocado"
    bare.mkdir()
    wt = _fake_worktree(tmp_path, "gitdir: ADMIN", str(bare))
    assert linked_worktree_at(wt) is None
    assert meta_avocado_worktree(wt / "x.yml") is None


def test_worktree_of_other_repo_not_meta_avocado(tmp_path: Path) -> None:
    main = tmp_path / "avocado-os"
    (main / ".git").mkdir(parents=True)
    wt = _fake_worktree(tmp_path, "gitdir: ADMIN", str(main / ".git"))
    yml = wt / "m.yml"
    yml.write_text("machine: x\n")
    found = linked_worktree_of(yml)
    assert found is not None
    assert found.main_checkout == main.resolve()
    assert meta_avocado_worktree(yml) is None


def test_meta_avocado_wrapper_text_pins_meta_avocado_to_worktree(meta_avocado_worktree_layout) -> None:
    lay = meta_avocado_worktree_layout
    found = linked_worktree_at(lay.worktree)
    assert found is not None
    data = yaml.safe_load(meta_avocado_wrapper_text(found.checkout, lay.kas_yaml))
    assert data["repos"]["meta-avocado"]["path"] == str(lay.worktree)
    assert data["header"]["includes"][0] == {"repo": "meta-avocado", "file": "kas/machine/m.yml"}


def test_meta_avocado_wrapper_text_quotes_a_kas_path_that_is_not_plain_yaml(meta_avocado_worktree_layout) -> None:
    """A kas file name with ``: `` or `` #`` must reach kas as one string, not as YAML structure."""
    lay = meta_avocado_worktree_layout
    found = linked_worktree_at(lay.worktree)
    assert found is not None
    odd = lay.worktree / "kas" / "machine" / "a: b #c.yml"
    odd.write_text("machine: x\n")
    data = yaml.safe_load(meta_avocado_wrapper_text(found.checkout, odd))
    assert data["header"]["includes"][0] == {"repo": "meta-avocado", "file": "kas/machine/a: b #c.yml"}


def test_meta_avocado_wrapper_text_keeps_characters_outside_the_bmp(tmp_path: Path) -> None:
    """``json.dumps`` escapes U+1F600 as a surrogate pair that YAML does not recombine."""
    checkout = tmp_path / "wt-\U0001f600"
    kas_yaml = checkout / "kas" / "m-\U0001f600.yml"
    kas_yaml.parent.mkdir(parents=True)
    kas_yaml.write_text("machine: x\n")
    data = yaml.safe_load(meta_avocado_wrapper_text(checkout.resolve(), kas_yaml))
    assert data["repos"]["meta-avocado"]["path"] == str(checkout.resolve())
    assert data["header"]["includes"][0]["file"] == "kas/m-\U0001f600.yml"


def test_meta_avocado_checkout_for_worktree_is_the_worktree(meta_avocado_worktree_layout) -> None:
    """The ``.worktrees/meta-avocado`` container is also named meta-avocado; the worktree must win."""
    lay = meta_avocado_worktree_layout
    assert meta_avocado_checkout(lay.kas_yaml) == lay.worktree.resolve()


def test_meta_avocado_checkout_for_main_checkout(meta_avocado_worktree_layout) -> None:
    lay = meta_avocado_worktree_layout
    assert meta_avocado_checkout(lay.main / "kas" / "machine" / "m.yml") == lay.main.resolve()


def test_meta_avocado_checkout_none_outside_meta_avocado(tmp_path: Path) -> None:
    yml = tmp_path / "other" / "kas" / "m.yml"
    yml.parent.mkdir(parents=True)
    yml.write_text("machine: x\n")
    assert meta_avocado_checkout(yml) is None


def test_meta_avocado_wrapper_text_main_checkout_uses_absolute_path(meta_avocado_worktree_layout) -> None:
    lay = meta_avocado_worktree_layout
    checkout = lay.main.resolve()
    data = yaml.safe_load(meta_avocado_wrapper_text(checkout, lay.main / "kas" / "machine" / "m.yml"))
    path = data["repos"]["meta-avocado"]["path"]
    assert path == str(checkout)
    assert Path(path).is_absolute()
    assert data["header"] == {
        "version": 16,
        "includes": [{"repo": "meta-avocado", "file": "kas/machine/m.yml"}],
    }


def test_meta_avocado_wrapper_text_renders_exact_text_for_a_worktree(meta_avocado_worktree_layout) -> None:
    lay = meta_avocado_worktree_layout
    found = linked_worktree_at(lay.worktree)
    assert found is not None
    expected = (
        "header:\n"
        "  version: 16\n"
        "  includes:\n"
        "    - repo: meta-avocado\n"
        '      file: "kas/machine/m.yml"\n'
        "repos:\n"
        "  meta-avocado:\n"
        f"    path: {json.dumps(str(lay.worktree.resolve()), ensure_ascii=False)}\n"
    )
    assert meta_avocado_wrapper_text(found.checkout, lay.kas_yaml) == expected


def test_meta_avocado_pin_text_pins_only_the_checkout(meta_avocado_worktree_layout) -> None:
    checkout = meta_avocado_worktree_layout.worktree
    data = yaml.safe_load(meta_avocado_pin_text(checkout))
    assert data == {"header": {"version": 16}, "repos": {"meta-avocado": {"path": str(checkout.resolve())}}}


def test_meta_avocado_pin_text_quotes_a_path_that_is_not_plain_yaml(tmp_path: Path) -> None:
    checkout = tmp_path / "a: b #c"
    checkout.mkdir()
    data = yaml.safe_load(meta_avocado_pin_text(checkout))
    assert data["repos"]["meta-avocado"]["path"] == str(checkout.resolve())


def test_meta_avocado_pin_text_keeps_characters_outside_the_bmp(tmp_path: Path) -> None:
    checkout = tmp_path / "wt-\U0001f600"
    checkout.mkdir()
    data = yaml.safe_load(meta_avocado_pin_text(checkout))
    assert data["repos"]["meta-avocado"]["path"] == str(checkout.resolve())


def test_meta_avocado_pin_text_repos_match_the_wrapper(meta_avocado_worktree_layout) -> None:
    lay = meta_avocado_worktree_layout
    pin = yaml.safe_load(meta_avocado_pin_text(lay.worktree))
    wrapper = yaml.safe_load(meta_avocado_wrapper_text(lay.worktree, lay.kas_yaml))
    assert pin["repos"] == wrapper["repos"]


def test_meta_avocado_pin_text_renders_a_relative_checkout_absolute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "meta-avocado").mkdir()
    monkeypatch.chdir(tmp_path)
    data = yaml.safe_load(meta_avocado_pin_text(Path("meta-avocado")))
    path = data["repos"]["meta-avocado"]["path"]
    assert Path(path).is_absolute()
    assert path == str((tmp_path / "meta-avocado").resolve())


# --- worktree-aware workspace detection ------------------------------------


def _git(*args: str) -> None:
    import subprocess

    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
    ident = ["-c", "user.email=t@example.invalid", "-c", "user.name=t"]
    subprocess.run(["git", *ident, *args], check=True, capture_output=True, env=env)


def test_worktree_detect_kas_workspace_returns_main_parent(meta_avocado_worktree_layout) -> None:
    lay = meta_avocado_worktree_layout
    assert detect_kas_workspace(lay.kas_yaml) == lay.ws.resolve()
    assert detect_kas_workspace(lay.kas_yaml).name != ".worktrees"


def test_worktree_main_checkout_still_resolves_to_ws(meta_avocado_worktree_layout) -> None:
    lay = meta_avocado_worktree_layout
    assert detect_kas_workspace(lay.main / "kas" / "machine" / "m.yml") == lay.ws.resolve()


def test_worktree_without_meta_avocado_component_resolves_to_ws(meta_avocado_worktree_layout, tmp_path: Path) -> None:
    lay = meta_avocado_worktree_layout
    wt2 = tmp_path / "elsewhere" / "wt2"
    wt2.parent.mkdir(parents=True)
    _git("-C", str(lay.main), "worktree", "add", "-q", str(wt2), "-b", "wt2")
    kas = wt2 / "kas" / "machine" / "m.yml"
    assert "meta-avocado" not in kas.resolve().parts
    assert detect_kas_workspace(kas) == lay.ws.resolve()
    assert is_meta_avocado_yaml(kas) is True


def test_worktree_of_other_repo_name_uses_existing_walk(tmp_path: Path) -> None:
    main = tmp_path / "ws" / "avocado-os"
    (main / "kas").mkdir(parents=True)
    _git("init", "-q", "-b", "main", str(main))
    (main / "kas" / "m.yml").write_text("machine: x\n")
    _git("-C", str(main), "add", "-A")
    _git("-C", str(main), "commit", "-q", "-m", "i")
    wt = tmp_path / "other" / "wt"
    wt.parent.mkdir()
    _git("-C", str(main), "worktree", "add", "-q", str(wt), "-b", "wt")
    kas = wt / "kas" / "m.yml"
    assert meta_avocado_worktree(kas) is None
    assert detect_kas_workspace(kas) == kas.resolve().parent
    assert is_meta_avocado_yaml(kas) is False


def test_worktree_workspace_resolves_oe_core_release_key(meta_avocado_worktree_layout) -> None:
    from bakar.buildtools import resolve_oe_core_release_key

    lay = meta_avocado_worktree_layout
    assert resolve_oe_core_release_key(detect_kas_workspace(lay.kas_yaml)) == "wrynose"


def test_worktree_include_follows_worktree_copy_not_main(meta_avocado_worktree_layout) -> None:
    lay = meta_avocado_worktree_layout
    (lay.main / "kas" / "inc.yml").write_text("machine: main-machine\n")
    (lay.worktree / "kas" / "inc.yml").write_text("machine: wt-machine\n")
    entry = lay.worktree / "kas" / "entry.yml"
    entry.write_text(
        "header:\n  version: 16\n  includes:\n    - repo: meta-avocado\n      file: kas/inc.yml\n"
        "repos:\n  meta-avocado:\n    path: meta-avocado\n"
    )
    assert machine_from_yaml(entry) == "wt-machine"


# --- repository identity from the origin remote ------------------------------

_PUBLIC_URL = "https://example.invalid/peridio/meta-avocado.git"
_NONPUBLIC_URL = "https://example.invalid/peridio/meta-avocado-nonpublic.git"


def _clone(directory: Path, origin: str | None) -> Path:
    """Init a repo at ``directory`` with one empty commit and an optional origin; return its kas file."""
    directory.mkdir(parents=True, exist_ok=True)
    _git("init", "-q", "-b", "main", str(directory))
    if origin is not None:
        _git("-C", str(directory), "remote", "add", "origin", origin)
    _git("-C", str(directory), "commit", "-q", "--allow-empty", "-m", "init")
    return _kas_in(directory)


def _kas_in(checkout: Path) -> Path:
    kas = checkout / "kas" / "machine" / "m.yml"
    kas.parent.mkdir(parents=True, exist_ok=True)
    kas.write_text("machine: qemux86-64\n")
    return kas


def _bare_with_worktree(tmp_path: Path, bare_name: str, origin: str) -> tuple[Path, Path]:
    """A bare repo ``srv/<bare_name>`` holding one pushed commit, with a worktree at ``wts/zedx``."""
    bare = tmp_path / "srv" / bare_name
    bare.parent.mkdir(parents=True)
    _git("init", "-q", "--bare", "-b", "main", str(bare))
    _git("-C", str(bare), "remote", "add", "origin", origin)
    seed = tmp_path / "seed"
    _clone(seed, None)
    _git("-C", str(seed), "push", "-q", str(bare), "main")
    wt = tmp_path / "wts" / "zedx"
    wt.parent.mkdir(parents=True)
    _git("-C", str(bare), "worktree", "add", "-q", str(wt), "main")
    return bare, _kas_in(wt)


def test_origin_identity_public_clone_is_accepted(tmp_path: Path) -> None:
    checkout = tmp_path / "ws" / "meta-avocado"
    kas = _clone(checkout, _PUBLIC_URL)
    assert is_meta_avocado_yaml(kas) is True
    assert meta_avocado_checkout(kas) == checkout.resolve()


def test_origin_identity_worktree_of_public_clone_is_accepted(tmp_path: Path) -> None:
    main = tmp_path / "ws" / "meta-avocado"
    _clone(main, _PUBLIC_URL)
    wt = tmp_path / ".worktrees" / "meta-avocado" / "zedx"
    wt.parent.mkdir(parents=True)
    _git("-C", str(main), "worktree", "add", "-q", str(wt), "-b", "zedx")
    kas = _kas_in(wt)
    assert is_meta_avocado_yaml(kas) is True
    found = meta_avocado_worktree(kas)
    assert found is not None
    assert found.checkout == wt.resolve()
    assert meta_avocado_checkout(kas) == wt.resolve()


def test_origin_identity_renamed_public_clone_stays_rejected(tmp_path: Path) -> None:
    """Documented limit: the origin only vetoes, so a differently named meta-avocado clone is not found."""
    kas = _clone(tmp_path / "ws" / "avocado-renamed", _PUBLIC_URL)
    assert is_meta_avocado_yaml(kas) is False
    assert meta_avocado_checkout(kas) is None


def test_origin_identity_nonpublic_clone_under_its_own_name_is_rejected(tmp_path: Path) -> None:
    kas = _clone(tmp_path / "ws" / "meta-avocado-nonpublic", _NONPUBLIC_URL)
    assert is_meta_avocado_yaml(kas) is False
    assert meta_avocado_checkout(kas) is None


def test_origin_identity_without_repository_or_origin(tmp_path: Path) -> None:
    plain = _kas_in(tmp_path / "ws" / "plain")
    assert is_meta_avocado_yaml(plain) is False
    assert meta_avocado_checkout(plain) is None
    checkout = tmp_path / "other" / "meta-avocado"
    kas = _clone(checkout, None)
    assert _origin_repo_name(kas) is None
    assert is_meta_avocado_yaml(kas) is True
    assert meta_avocado_checkout(kas) == checkout.resolve()


def test_origin_identity_nonpublic_clone_named_meta_avocado_is_rejected(tmp_path: Path) -> None:
    kas = _clone(tmp_path / "ws" / "meta-avocado", _NONPUBLIC_URL)
    assert is_meta_avocado_yaml(kas) is False
    assert meta_avocado_checkout(kas) is None
    assert meta_avocado_worktree(kas) is None


def test_origin_identity_nonpublic_clone_nested_under_meta_avocado_is_rejected(tmp_path: Path) -> None:
    kas = _clone(tmp_path / "meta-avocado" / "nonpublic", _NONPUBLIC_URL)
    assert "meta-avocado" in kas.resolve().parts
    assert is_meta_avocado_yaml(kas) is False
    assert meta_avocado_checkout(kas) is None
    assert meta_avocado_worktree(kas) is None


def test_origin_identity_worktree_of_bare_meta_avocado_is_accepted(tmp_path: Path) -> None:
    bare, kas = _bare_with_worktree(tmp_path, "meta-avocado.git", _PUBLIC_URL)
    assert "meta-avocado" not in kas.resolve().parts
    assert is_meta_avocado_yaml(kas) is True
    found = meta_avocado_worktree(kas)
    assert found is not None
    assert found.main_checkout == bare.resolve().with_name("meta-avocado")
    assert found.checkout == (tmp_path / "wts" / "zedx").resolve()
    assert meta_avocado_checkout(kas) == found.checkout
    assert detect_kas_workspace(kas) == bare.resolve().parent


def test_origin_identity_worktree_of_other_bare_repository_is_rejected(tmp_path: Path) -> None:
    _bare, kas = _bare_with_worktree(tmp_path, "other.git", "https://example.invalid/peridio/other.git")
    assert linked_worktree_of(kas) is None
    assert meta_avocado_worktree(kas) is None
    assert is_meta_avocado_yaml(kas) is False


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("git@github.com:peridio/meta-avocado.git", "meta-avocado"),
        ("https://example.invalid/peridio/meta-avocado/", "meta-avocado"),
        ("/srv/git/meta-avocado.git", "meta-avocado"),
        (_NONPUBLIC_URL, "meta-avocado-nonpublic"),
        ("", None),
    ],
)
def test_origin_identity_url_forms(tmp_path: Path, url: str, expected: str | None) -> None:
    checkout = tmp_path / "repo"
    kas = _clone(checkout, None)
    _git("-C", str(checkout), "config", "remote.origin.url", url)
    assert _origin_repo_name(kas) == expected
    assert _origin_repo_name(checkout) == expected


def test_origin_identity_absent_origin_gives_none(tmp_path: Path) -> None:
    checkout = tmp_path / "repo"
    kas = _clone(checkout, None)
    assert _origin_repo_name(kas) is None
    assert _origin_repo_name(tmp_path / "nowhere" / "m.yml") is None


def test_origin_identity_git_unavailable_falls_back_to_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    public = _clone(tmp_path / "a" / "meta-avocado", _PUBLIC_URL)
    nonpublic = _clone(tmp_path / "b" / "meta-avocado", _NONPUBLIC_URL)
    monkeypatch.setattr(bakar.worktree, "git_stdout", lambda *_a, **_k: None)
    assert is_meta_avocado_yaml(public) is True
    assert is_meta_avocado_yaml(nonpublic) is True
    assert meta_avocado_checkout(nonpublic) == (tmp_path / "b" / "meta-avocado").resolve()


# --- workspace detection applies the origin identity rule --------------------

_GH_NONPUBLIC = "git@github.com:x/meta-avocado-nonpublic.git"
_GH_PUBLIC = "git@github.com:avocado-linux/meta-avocado.git"


def test_workspace_vetoed_clone_named_meta_avocado_resolves_to_kas_parent(tmp_path: Path) -> None:
    kas = _clone(tmp_path / "ws" / "meta-avocado", _GH_NONPUBLIC)
    assert is_meta_avocado_yaml(kas) is False
    assert detect_kas_workspace(kas) == kas.resolve().parent
    assert detect_kas_workspace(kas).name == "machine"


def test_workspace_vetoed_clone_under_bakar_toml_resolves_to_that_ancestor(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / ".bakar.toml").write_text("")
    kas = _clone(root / "ws" / "meta-avocado", _GH_NONPUBLIC)
    assert detect_kas_workspace(kas) == root.resolve()


def test_workspace_public_clone_resolves_to_meta_avocado_parent(tmp_path: Path) -> None:
    checkout = tmp_path / "ws" / "meta-avocado"
    kas = _clone(checkout, _GH_PUBLIC)
    assert detect_kas_workspace(kas) == checkout.resolve().parent


def test_workspace_clone_without_origin_resolves_to_meta_avocado_parent(tmp_path: Path) -> None:
    checkout = tmp_path / "ws" / "meta-avocado"
    kas = _clone(checkout, None)
    assert detect_kas_workspace(kas) == checkout.resolve().parent


def test_workspace_real_clone_under_bakar_toml_still_resolves_to_clone_parent(tmp_path: Path) -> None:
    """The ancestor walk runs before the marker walk, so a .bakar.toml further up does not win."""
    root = tmp_path / "root"
    root.mkdir()
    (root / ".bakar.toml").write_text("")
    checkout = root / "ws" / "meta-avocado"
    kas = _clone(checkout, _GH_PUBLIC)
    assert detect_kas_workspace(kas) == checkout.resolve().parent


def test_workspace_generated_yaml_skips_vetoed_meta_avocado_sibling(tmp_path: Path) -> None:
    """A vetoed meta-avocado sibling is not a workspace marker for a generated YAML beside it."""
    root = tmp_path / "sources"
    _clone(root / "meta-avocado", _GH_NONPUBLIC)
    build = root / "build-x"
    build.mkdir()
    p = build / "foo.yml"
    p.write_text("machine: qemuarm64\n")
    assert detect_kas_workspace(p) == build.resolve()


# ---------------------------------------------------------------------------
# Unparseable kas YAML surfaces as "unknown" / None / ReleaseRoutingError
# ---------------------------------------------------------------------------


def _bad_kas_yaml(tmp_path: Path, kind: str) -> Path:
    """Return a path whose kas YAML read fails in the way ``kind`` names."""
    path = tmp_path / "bad.yml"
    if kind == "date":
        path.write_text("date: 2026-02-30\n", encoding="utf-8")
    elif kind == "bigint":
        path.write_text("n: " + "9" * 5000 + "\n", encoding="utf-8")
    elif kind == "deep":
        path.write_text("{a: " * 5000, encoding="utf-8")
    elif kind == "utf8":
        path.write_bytes(b"machine: \xff\xfe\n")
    else:
        path.mkdir()
    return path


UNPARSEABLE_KINDS = ["date", "bigint", "deep", "utf8", "directory"]


@pytest.mark.parametrize("kind", UNPARSEABLE_KINDS)
def test_detect_bsp_from_yaml_unparseable_is_unknown(tmp_path: Path, kind: str) -> None:
    assert detect_bsp_from_yaml(_bad_kas_yaml(tmp_path, kind)) == "unknown"


@pytest.mark.parametrize("kind", UNPARSEABLE_KINDS)
def test_machine_from_yaml_unparseable_is_none(tmp_path: Path, kind: str) -> None:
    assert machine_from_yaml(_bad_kas_yaml(tmp_path, kind)) is None


@pytest.mark.parametrize("kind", ["date", "bigint", "deep", "utf8"])
def test_read_kas_repos_unparseable_raises_routing_error_naming_path(tmp_path: Path, kind: str) -> None:
    from bakar.bsp_detect import _read_kas_repos
    from bakar.release_workspace import ReleaseRoutingError

    path = _bad_kas_yaml(tmp_path, kind)
    with pytest.raises(ReleaseRoutingError) as exc:
        _read_kas_repos(path, tmp_path)
    assert str(path) in str(exc.value)


def test_machine_from_stack_takes_the_last_file_that_names_one(tmp_path: Path) -> None:
    files = []
    for name, body in (("a", "machine: qemux86-64\n"), ("b", "machine: qemuarm64\n"), ("c", "")):
        path = tmp_path / f"{name}.yml"
        path.write_text(f"header:\n  version: 14\n{body}")
        files.append(path)

    assert machine_from_stack(files) == "qemuarm64"
