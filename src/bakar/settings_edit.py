"""Read and write single ``config.toml`` settings by dotted key.

The key maps and the raw TOML read and write stay in :mod:`bakar.user_config`;
the value checks are in :mod:`bakar.user_config_validate`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from bakar import user_config, user_config_validate

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from pathlib import Path


@dataclass(frozen=True)
class _SettingSpec:
    """Where a dotted setting key lives in the TOML tree and its declared type.

    ``section`` is the table path (e.g. ``("defaults", "nxp")`` or ``("build",)``),
    ``key`` is the leaf key within that table, and ``field`` is the
    :class:`UserConfig` field it loads into. ``is_bool``, ``is_int``, and
    ``is_float`` are derived from the field-type sets so the dotted-key registry
    shares one source of truth with :func:`load_user_config`.
    """

    section: tuple[str, ...]
    key: str
    field: str
    is_bool: bool
    is_int: bool
    is_float: bool = False


def _build_settings_schema() -> dict[str, _SettingSpec]:
    """Derive the dotted-key registry from the existing key mappings.

    Each ``(section, mapping)`` pair yields one dotted key per TOML key; the
    type is looked up from the mapped dataclass field's membership in
    ``_BOOL_FIELDS``. Keeping this derivation here means a new key added to a
    mapping automatically gains a dotted setting with no second edit.
    """
    schema: dict[str, _SettingSpec] = {}
    table_specs = (
        (("defaults", "nxp"), user_config._NXP_KEYS),
        (("defaults", "ti"), user_config._TI_KEYS),
        (("build",), user_config._BUILD_KEYS),
        (("layers",), user_config._LAYERS_KEYS),
        (("host",), user_config._HOST_KEYS),
        (("workspaces",), user_config._WORKSPACES_KEYS),
        (("dispatch",), user_config._DISPATCH_KEYS),
    )
    for section, mapping in table_specs:
        for key, field in mapping.items():
            dotted = ".".join((*section, key))
            schema[dotted] = _SettingSpec(
                section=section,
                key=key,
                field=field,
                is_bool=field in user_config_validate._BOOL_FIELDS,
                is_int=field in user_config_validate._INT_FIELDS,
                is_float=field in user_config_validate._PSI_FIELDS
                or field in user_config_validate._SCOPE_FRACTION_FIELDS
                or field in {"disk_free_threshold_gb", "host_mem_min_gb"},
            )
    return schema


SETTINGS_SCHEMA: dict[str, _SettingSpec] = _build_settings_schema()

_TRUE_LITERALS = {"true", "1"}
_FALSE_LITERALS = {"false", "0"}


def _config_path(path: Path | None) -> Path:
    if path is None:
        return user_config.user_config_path()
    return path


def _require_known(key: str) -> _SettingSpec:
    spec = SETTINGS_SCHEMA.get(key)
    if spec is None:
        raise ValueError(f"unrecognized setting key: {key!r}")
    return spec


def _coerce_bool(raw_value: str) -> bool:
    lowered = raw_value.strip().lower()
    if lowered in _TRUE_LITERALS:
        return True
    if lowered in _FALSE_LITERALS:
        return False
    raise ValueError(f"value for boolean key must be one of true/false/1/0, got {raw_value!r}")


def _coerce_int(spec: _SettingSpec, raw_value: str) -> int:
    try:
        v = int(raw_value)
    except ValueError:
        raise ValueError(f"value for integer key {spec.key!r} must be a valid integer, got {raw_value!r}") from None
    if spec.key == "stall_abort_secs" and v < 0:
        raise ValueError(f"value for {spec.key!r} must be >= 0 (0 disables), got {v}")
    if (
        spec.key in user_config._HOST_KEYS
        or spec.key in user_config_validate._PARALLELISM_FIELDS
        or spec.key == "snapshot_untracked_cap_mb"
    ) and v <= 0:
        raise ValueError(f"value for {spec.key!r} must be > 0, got {v}")
    if spec.key == "scope_oom_score_adjust" and not 0 <= v <= 1000:
        raise ValueError(f"value for {spec.key!r} must be in [0, 1000] (0 disables), got {v}")
    if spec.key in user_config_validate._SCOPE_WEIGHT_FIELDS and not 0 <= v <= 10000:
        raise ValueError(f"value for {spec.key!r} must be in [0, 10000] (0 disables), got {v}")
    return v


def _coerce_float(spec: _SettingSpec, raw_value: str) -> float:
    try:
        v = float(raw_value)
    except ValueError:
        raise ValueError(f"value for {spec.key!r} must be a number, got {raw_value!r}") from None
    if spec.key in {"disk_free_threshold_gb", "mem_min_gb"}:
        if v <= 0:
            raise ValueError(f"value for {spec.key!r} must be > 0, got {v}")
    elif spec.key in user_config_validate._SCOPE_FRACTION_FIELDS:
        if not 0 <= v <= 1:
            raise ValueError(f"value for {spec.key!r} must be a fraction in [0, 1] (0 disables), got {v}")
    elif v < 1:
        raise ValueError(f"value for {spec.key!r} must be >= 1 (bitbake minimum), got {v}")
    return v


def _coerce_str(spec: _SettingSpec, raw_value: str) -> str:
    dotted = ".".join((*spec.section, spec.key))
    for label, allowed in user_config_validate._TEMPLATE_PLACEHOLDERS.values():
        if label == dotted:
            user_config_validate._check_placeholders(label, raw_value, allowed)
    if dotted == "workspaces.template":
        user_config_validate._check_path_setting("workspaces_template", raw_value)
    elif dotted == "dispatch.worktree_root":
        user_config_validate._check_path_setting("dispatch_worktree_root", raw_value)
    elif dotted == "dispatch.layer_repo_dir":
        user_config_validate._check_path_setting("dispatch_layer_repo_dir", raw_value)
    return raw_value


def _coerce(spec: _SettingSpec, raw_value: str) -> str | bool | int | float:
    if spec.is_bool:
        return _coerce_bool(raw_value)
    if spec.is_int:
        return _coerce_int(spec, raw_value)
    if spec.is_float:
        return _coerce_float(spec, raw_value)
    return _coerce_str(spec, raw_value)


def _checked_value(spec: _SettingSpec, raw_value: str, config_path: Path) -> str | bool | int | float:
    """Coerce ``raw_value``, then apply the loader's own rules; ``config_path`` only names the file."""
    value = _coerce(spec, raw_value)
    user_config_validate._check_type(spec.field, value, config_path)
    return value


def _load_for_write(config_path: Path) -> dict[str, object]:
    """Load the file for a rewrite, refusing one a newer bakar wrote.

    ``settings`` runs past a config the loader refuses so it can be repaired, but
    this version's keys and values do not belong in a newer schema.
    """
    data = user_config._load_raw(config_path)
    version = data.get("config_version", 0)
    if isinstance(version, int) and version > user_config.CURRENT_CONFIG_VERSION:
        raise ValueError(
            f"{config_path}: config_version {version} is newer than this bakar supports "
            f"(max {user_config.CURRENT_CONFIG_VERSION}); upgrade bakar to change it"
        )
    return data


def get_setting(key: str, path: Path | None = None) -> str | bool | int | float | None:
    """Return the current value of a recognized dotted ``key``.

    Returns ``None`` when the key is recognized but absent from the config file
    (or the file does not exist). Raises ``ValueError`` for an unrecognized key.
    """
    spec = _require_known(key)
    data = user_config._load_raw(_config_path(path))
    table: object = data
    for part in spec.section:
        if not isinstance(table, dict):
            return None
        table = table.get(part, {})
    if not isinstance(table, dict):
        return None
    value = table.get(spec.key)
    return value if isinstance(value, str | bool | int | float) else None


def set_setting(key: str, raw_value: str, path: Path | None = None) -> None:
    """Coerce and write a recognized dotted ``key`` to the config file.

    Rejects an unrecognized key with ``ValueError`` before touching the file.
    Boolean keys accept ``"true"``/``"false"``/``"1"``/``"0"`` (any other value
    raises ``ValueError``). Creates the file and parent directory if absent and
    preserves every other key already in the file.
    """
    spec = _require_known(key)
    config_path = _config_path(path)
    value = _checked_value(spec, raw_value, config_path)
    with user_config.settings_lock(config_path):
        data = _load_for_write(config_path)
        table: dict[str, object] = data
        for part in spec.section:
            existing = table.get(part)
            if not isinstance(existing, dict):
                existing = {}
                table[part] = existing
            table = existing
        table[spec.key] = value
        user_config._dump_raw(config_path, data)


def unset_setting(key: str, path: Path | None = None) -> None:
    """Remove a recognized dotted ``key`` from the config file.

    Prunes any table left empty by the removal. Rejects an unrecognized key with
    ``ValueError``. A no-op (no write) when the key or its containing tables are
    already absent.
    """
    spec = _require_known(key)
    config_path = _config_path(path)
    if not config_path.exists():
        return
    with user_config.settings_lock(config_path):
        data = _load_for_write(config_path)

        # Walk to the leaf table, recording the chain so emptied tables can be
        # pruned bottom-up after the removal.
        chain: list[tuple[dict[str, object], str]] = []
        table: object = data
        for part in spec.section:
            if not isinstance(table, dict) or not isinstance(table.get(part), dict):
                return
            chain.append((table, part))
            table = table[part]

        if not isinstance(table, dict) or spec.key not in table:
            return
        del table[spec.key]

        for parent, part in reversed(chain):
            child = parent.get(part)
            if isinstance(child, dict) and not child:
                del parent[part]

        user_config._dump_raw(config_path, data)


def apply_settings(
    sets: Mapping[str, str],
    unsets: Iterable[str] = (),
    path: Path | None = None,
) -> None:
    """Validate every change, then apply all of them with one atomic write.

    Every key and value is checked before the file is read, so a bad entry
    raises ``ValueError`` with the file untouched. A key in both ``sets`` and
    ``unsets`` is rejected. Both empty: returns without creating the file.
    """
    unset_keys = list(unsets)
    if not sets and not unset_keys:
        return
    config_path = _config_path(path)
    set_specs = [(spec := _require_known(key), _checked_value(spec, raw, config_path)) for key, raw in sets.items()]
    unset_specs = [_require_known(key) for key in unset_keys]
    overlap = sorted(set(sets) & set(unset_keys))
    if overlap:
        raise ValueError(f"setting key appears in both sets and unsets: {overlap[0]!r}")

    if not sets and not config_path.exists():
        return
    with user_config.settings_lock(config_path):
        data = _load_for_write(config_path)

        for spec, value in set_specs:
            table: dict[str, object] = data
            for part in spec.section:
                existing = table.get(part)
                if not isinstance(existing, dict):
                    existing = {}
                    table[part] = existing
                table = existing
            table[spec.key] = value

        for spec in unset_specs:
            chain: list[tuple[dict[str, object], str]] = []
            node: object = data
            for part in spec.section:
                if not isinstance(node, dict) or not isinstance(node.get(part), dict):
                    break
                chain.append((node, part))
                node = node[part]
            else:
                if isinstance(node, dict) and spec.key in node:
                    del node[spec.key]
                    for parent, part in reversed(chain):
                        child = parent.get(part)
                        if isinstance(child, dict) and not child:
                            del parent[part]

        user_config._dump_raw(config_path, data)


def set_buildtools_dir_for_release(release_key: str, value: str, path: Path | None = None) -> None:
    """Persist one release's buildtools dir under [build.buildtools_dirs].

    Preserves every other release's entry already recorded there, unlike
    set_setting (which targets scalar [build] keys and would clobber the
    whole table if pointed at it).
    """
    config_path = _config_path(path)
    with user_config.settings_lock(config_path):
        data = _load_for_write(config_path)
        build = data.get("build")
        if not isinstance(build, dict):
            build = {}
            data["build"] = build
        dirs = build.get("buildtools_dirs")
        if not isinstance(dirs, dict):
            dirs = {}
            build["buildtools_dirs"] = dirs
        dirs[release_key] = value
        user_config._dump_raw(config_path, data)


def list_settings(path: Path | None = None) -> dict[str, str | bool | int | float | None]:
    """Return every recognized key mapped to its current value or ``None``.

    Keys absent from the file (or when no file exists) map to ``None``. Order
    follows :data:`SETTINGS_SCHEMA` insertion order.
    """
    return {key: get_setting(key, path) for key in SETTINGS_SCHEMA}
