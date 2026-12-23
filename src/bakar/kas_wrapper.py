"""Render the kas wrapper and pin files that hold repositories on a local checkout.

Pure text builders for a meta-avocado checkout and for a layer repository that
depends on a pinned meta-avocado. Nothing here writes a file or starts kas.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from bakar.bsp_detect import LayerRepo


def _own_repo_pin_block(checkout: Path) -> str:
    """Render the kas ``repos`` block pinning ``meta-avocado`` to an already resolved ``checkout``."""
    return f"repos:\n  meta-avocado:\n    path: {json.dumps(str(checkout), ensure_ascii=False)}\n"


def meta_avocado_wrapper_text(checkout: Path, kas_yaml: Path) -> str:
    """Render a kas wrapper YAML that pins ``meta-avocado`` to ``checkout`` by absolute path."""
    checkout = checkout.resolve()
    rel = kas_yaml.resolve().relative_to(checkout).as_posix()
    return (
        "header:\n"
        "  version: 16\n"
        "  includes:\n"
        "    - repo: meta-avocado\n"
        f"      file: {json.dumps(rel, ensure_ascii=False)}\n"
    ) + _own_repo_pin_block(checkout)


def meta_avocado_pin_text(checkout: Path) -> str:
    """Render the kas file bakar merges after every overlay to keep ``meta-avocado`` on ``checkout``.

    kas lets the last file win, so an overlay naming its own ``meta-avocado``
    repo would otherwise move it away from the checkout the wrapper pins.
    """
    checkout = checkout.resolve()
    return "header:\n  version: 16\n" + _own_repo_pin_block(checkout)


def _layer_entry_rel(layer: LayerRepo) -> str:
    if layer.entry is None:
        raise ValueError("the layer repository carries no entry file")
    return layer.entry.resolve().relative_to(layer.checkout.resolve()).as_posix()


# Declares the checkout root in the wrappers when the layer repository is a
# subdirectory of it, so the entry file can be included from the root without
# the root (not a bitbake layer) joining bblayers.
LAYER_CHECKOUT_REPO = "bakar-layer-checkout"


_PLAIN_YAML_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9._-]*")
_YAML_RESERVED_WORDS = frozenset({"y", "n", "yes", "no", "on", "off", "true", "false", "null"})


def _yaml_key(name: str) -> str:
    """Render ``name`` as a YAML key; ordinary names stay bare, anything YAML would read as another type is quoted.

    A repository name comes from a file in the user's checkout. Bare, ``on``
    would load as a boolean and ``a:b`` or ``a #b`` would change the mapping, so
    anything outside plain identifier characters, or one of the YAML 1.1 words,
    goes out as a JSON string, which is a valid YAML flow scalar.
    """
    if _PLAIN_YAML_KEY_RE.fullmatch(name) and name.lower() not in _YAML_RESERVED_WORDS:
        return name
    return json.dumps(name, ensure_ascii=False)


def _layer_pin_block(layer: LayerRepo) -> str:
    """Render the ``repos`` block declaring the layer repository by absolute path only.

    No ``layers`` key: kas then applies the entry's own layers, or its default
    (the repository root) when the entry declares none.
    """
    path = json.dumps(str(layer.layer_root), ensure_ascii=False)
    return f"repos:\n  {_yaml_key(layer.name)}:\n    path: {path}\n"


def _layer_include_repo(layer: LayerRepo) -> tuple[str, str]:
    """Return ``(repo key to include the entry through, extra repos block declaring it)``."""
    if layer.layer_root == layer.checkout.resolve():
        return _yaml_key(layer.name), ""
    path = json.dumps(str(layer.checkout.resolve()), ensure_ascii=False)
    block = f'  {LAYER_CHECKOUT_REPO}:\n    path: {path}\n    layers:\n      "": excluded\n'
    return LAYER_CHECKOUT_REPO, block


def layer_wrapper_text(layer: LayerRepo, dependency_path: Path, *, drop_url: bool = False) -> str:
    """Render a kas wrapper that includes the layer entry with both repositories pinned by path.

    ``dependency_path`` is where ``meta-avocado`` is declared, so the entry's
    ``repo: meta-avocado`` includes resolve against that content. The entry's
    own ``url`` for it survives the merge, and kas runs ``git remote set-url``
    in the declared directory for a repository that has one even with the
    checkout skipped; ``drop_url`` blanks it for a directory that is not a
    repository (the read-only export).
    """
    include_repo, checkout_block = _layer_include_repo(layer)
    text = (
        "header:\n"
        "  version: 16\n"
        "  includes:\n"
        f"    - repo: {include_repo}\n"
        f"      file: {json.dumps(_layer_entry_rel(layer), ensure_ascii=False)}\n"
        + _layer_pin_block(layer)
        + checkout_block
        + f"  meta-avocado:\n    path: {json.dumps(str(Path(dependency_path).resolve()), ensure_ascii=False)}\n"
    )
    return text + "    url: null\n" if drop_url else text


def layer_probe_wrapper_text(layer: LayerRepo, export_dir: Path) -> str:
    """Render the read-only probe wrapper: the dependency is the exported tree, declared without a url."""
    return layer_wrapper_text(layer, export_dir, drop_url=True)


def layer_pin_text(layer: LayerRepo) -> str:
    """Render the kas file merged after every overlay to keep the layer repository on its checkout."""
    return "header:\n  version: 16\n" + _layer_pin_block(layer)
