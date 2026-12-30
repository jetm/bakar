"""Tests for the ``bakar settings`` sub-app driven through Typer ``CliRunner``.

The CRUD functions in ``bakar.settings_edit`` resolve the live config path via
``_config_path(None)``, which defaults to ``~/.config/bakar/config.toml``. The
sub-app calls them with no path argument, so monkeypatching
``bakar.settings_edit._config_path`` to return a tmp path isolates every test
from the real config file.

``commands/settings.py`` writes the ``get`` and ``list`` payload (the
``key = value`` lines, the value, the ``(unset)`` marker) to stdout via
``typer.echo``; errors go to stderr through the shared ``Console(stderr=True)``
from ``commands/_app.py``. Payload assertions therefore read ``result.stdout``
and error assertions read ``result.stderr``.

Importing ``bakar.commands.settings`` registers the sub-app on the shared
``app`` (``cli.py`` does not import it yet - that wiring lands in task 5.1).
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING

import pytest

import bakar.commands.presets as presets_cmd
import bakar.commands.settings  # noqa: F401 - registers the settings sub-app on `app`
import bakar.settings_edit as settings_edit
import bakar.user_config as user_config
from bakar.cli import app
from bakar.commands import _app

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

    from typer.testing import CliRunner as _CliRunner

pytestmark = pytest.mark.unit


@pytest.fixture
def config_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect the default config path to a tmp file the test owns.

    The path does not exist on disk yet; ``set`` creates it on first write.
    """
    path = tmp_path / "config.toml"
    monkeypatch.setattr(settings_edit, "_config_path", lambda p: path if p is None else p)
    return path


def test_set_then_get_round_trips_a_value(runner: _CliRunner, config_path: Path) -> None:
    set_result = runner.invoke(app, ["settings", "set", "defaults.nxp.machine", "imx95-var-dart"])
    assert set_result.exit_code == 0, set_result.output

    get_result = runner.invoke(app, ["settings", "get", "defaults.nxp.machine"])
    assert get_result.exit_code == 0, get_result.output
    assert "imx95-var-dart" in get_result.output


def test_get_unrecognized_key_exits_nonzero(runner: _CliRunner, config_path: Path) -> None:
    result = runner.invoke(app, ["settings", "get", "not.a.real.key"])
    assert result.exit_code != 0
    assert "not.a.real.key" in result.output


def test_set_unrecognized_key_exits_nonzero_without_writing(runner: _CliRunner, config_path: Path) -> None:
    result = runner.invoke(app, ["settings", "set", "not.a.real.key", "value"])
    assert result.exit_code != 0
    assert "not.a.real.key" in result.output
    assert not config_path.exists()


def test_set_bool_key_with_bad_value_exits_nonzero(runner: _CliRunner, config_path: Path) -> None:
    result = runner.invoke(app, ["settings", "set", "build.show_doctor_report", "maybe"])
    assert result.exit_code != 0
    assert not config_path.exists()


def test_list_with_invalid_toml_exits_2_without_a_traceback(runner: _CliRunner, config_path: Path) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text("[build\n")

    result = runner.invoke(app, ["settings", "list"])

    assert result.exit_code == 2, result.output
    assert isinstance(result.exception, SystemExit)


@pytest.mark.parametrize("argv", [["set", "build.nproc", "8"], ["unset", "build.nproc"]])
def test_a_config_from_a_newer_bakar_is_not_rewritten(runner: _CliRunner, config_path: Path, argv: list[str]) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text("config_version = 999\n[build]\nnproc = 4\n")
    before = config_path.read_text()

    result = runner.invoke(app, ["settings", *argv])

    assert result.exit_code == 2, result.output
    assert config_path.read_text() == before


def test_list_shows_set_and_unset_keys(runner: _CliRunner, config_path: Path) -> None:
    set_result = runner.invoke(app, ["settings", "set", "defaults.nxp.machine", "imx95-var-dart"])
    assert set_result.exit_code == 0, set_result.output

    result = runner.invoke(app, ["settings", "list"])
    assert result.exit_code == 0, result.output
    # The key we set shows its value; an untouched key shows the unset marker.
    assert "defaults.nxp.machine" in result.output
    assert "imx95-var-dart" in result.output
    assert "defaults.ti.machine" in result.output
    assert "(unset)" in result.output


def test_list_with_no_config_file_shows_every_key_as_unset(runner: _CliRunner, config_path: Path) -> None:
    assert not config_path.exists()

    result = runner.invoke(app, ["settings", "list"])
    assert result.exit_code == 0, result.output
    # Every recognized key is listed, and each line carries the unset marker.
    for key in settings_edit.SETTINGS_SCHEMA:
        assert key in result.output
    assert result.output.count("(unset)") == len(settings_edit.SETTINGS_SCHEMA)


def test_unset_removes_a_key(runner: _CliRunner, config_path: Path) -> None:
    runner.invoke(app, ["settings", "set", "defaults.nxp.machine", "imx95-var-dart"])
    runner.invoke(app, ["settings", "set", "defaults.nxp.distro", "fsl-imx-wayland"])

    unset_result = runner.invoke(app, ["settings", "unset", "defaults.nxp.machine"])
    assert unset_result.exit_code == 0, unset_result.output

    assert runner.invoke(app, ["settings", "get", "defaults.nxp.machine"]).output.strip().endswith("(unset)")
    # The sibling key survives the removal.
    distro = runner.invoke(app, ["settings", "get", "defaults.nxp.distro"])
    assert "fsl-imx-wayland" in distro.output


def test_unset_absent_key_exits_zero_and_leaves_well_formed_file(runner: _CliRunner, config_path: Path) -> None:
    runner.invoke(app, ["settings", "set", "defaults.nxp.distro", "fsl-imx-wayland"])

    result = runner.invoke(app, ["settings", "unset", "defaults.nxp.machine"])
    assert result.exit_code == 0, result.output

    # The file still parses and the untouched key is intact.
    cfg = user_config.load_user_config(config_path)
    assert cfg.nxp_distro == "fsl-imx-wayland"
    assert cfg.nxp_machine is None


def test_settings_get_value_payload_on_stdout(runner: _CliRunner, config_path: Path) -> None:
    runner.invoke(app, ["settings", "set", "defaults.nxp.machine", "imx95-var-dart"])

    result = runner.invoke(app, ["settings", "get", "defaults.nxp.machine"])
    assert result.exit_code == 0, result.output
    assert result.stdout == "'imx95-var-dart'\n"
    assert result.stderr == ""

    unset = runner.invoke(app, ["settings", "get", "defaults.ti.machine"])
    assert unset.exit_code == 0, unset.output
    assert unset.stdout == "(unset)\n"


def test_settings_list_payload_on_stdout(runner: _CliRunner, config_path: Path) -> None:
    runner.invoke(app, ["settings", "set", "defaults.nxp.machine", "imx95-var-dart"])

    result = runner.invoke(app, ["settings", "list"])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert "defaults.nxp.machine = 'imx95-var-dart'" in lines
    assert "defaults.ti.machine = (unset)" in lines
    assert len(lines) == len(settings_edit.SETTINGS_SCHEMA)
    assert result.stderr == ""


def test_settings_get_value_with_markup_text_quotes_input_verbatim(runner: _CliRunner, config_path: Path) -> None:
    for value in ("imx[bold]8mp", "imx[/x]8mp"):
        set_result = runner.invoke(app, ["settings", "set", "defaults.nxp.machine", value])
        assert set_result.exit_code == 0, set_result.output

        result = runner.invoke(app, ["settings", "get", "defaults.nxp.machine"])
        assert result.exit_code == 0, result.output
        assert result.stdout == f"{value!r}\n"


def test_settings_error_quotes_input_verbatim(runner: _CliRunner, config_path: Path) -> None:
    key = "not.[/x]a.key"
    for verb in (["get", key], ["set", key, "v"], ["unset", key]):
        result = runner.invoke(app, ["settings", *verb])
        assert result.exit_code == 2, result.output
        assert key in result.stderr
        assert result.stdout == ""


_LOADER_REJECTS = [
    ("build.stop_grace_seconds", "-1", "stop_grace_seconds"),
    ("build.dl_mirror_paths", "rel/dir", "build.dl_mirror_paths"),
    ("build.dl_mirror_paths", "/a/../b", "build.dl_mirror_paths"),
    ("build.dl_mirror_paths", "  ", "build.dl_mirror_paths"),
]


@pytest.mark.parametrize(("key", "value", "named"), _LOADER_REJECTS)
def test_set_value_rejected_by_loader_leaves_file_alone(
    runner: _CliRunner, config_path: Path, key: str, value: str, named: str
) -> None:
    before = b'# keep me\n[defaults.nxp]\nmachine = "imx95-var-dart"\n'
    config_path.write_bytes(before)

    result = runner.invoke(app, ["settings", "set", key, "--", value])

    assert result.exit_code == 2, result.output
    assert named in result.stderr
    assert result.stdout == ""
    assert config_path.read_bytes() == before


@pytest.mark.parametrize(("key", "value", "named"), _LOADER_REJECTS)
def test_apply_settings_value_rejected_by_loader_writes_neither(
    tmp_path: Path, key: str, value: str, named: str
) -> None:
    path = tmp_path / "config.toml"
    before = b'[defaults.nxp]\nmachine = "imx95-var-dart"\n'
    path.write_bytes(before)

    with pytest.raises(ValueError, match=named):
        settings_edit.apply_settings({"defaults.ti.machine": "am62x-var-som", key: value}, path=path)

    assert path.read_bytes() == before


@pytest.mark.parametrize("value", ["-1", "0", "0.5", "99999", "", " ", "rel/dir", "/a/../b", "/a"])
def test_no_setting_is_written_that_is_rejected_by_loader(tmp_path: Path, value: str) -> None:
    for key in settings_edit.SETTINGS_SCHEMA:
        path = tmp_path / key / "config.toml"
        try:
            settings_edit.set_setting(key, value, path)
        except ValueError:
            assert not path.exists(), key
            continue
        user_config.load_user_config(path)


@pytest.fixture
def home_config(monkeypatch: pytest.MonkeyPatch) -> Path:
    """The config file in the per-test home, which the startup loaders and ``settings`` both read."""
    monkeypatch.setattr(_app, "_PRESETS", None)
    path = user_config.user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


_BAD_FILES = [
    ("[build]\nstop_grace_seconds = -1\n", "Invalid bakar config"),
    ('[build]\nstop_grace_seconds = -1\n[[presets]]\nrelease = "x"\n', "Invalid presets config"),
]


@pytest.mark.parametrize(("content", "warning"), _BAD_FILES)
def test_repair_unset_removes_the_refused_value(
    runner: _CliRunner, home_config: Path, content: str, warning: str
) -> None:
    home_config.write_text(content)

    result = runner.invoke(app, ["settings", "unset", "build.stop_grace_seconds"])

    assert result.exit_code == 0, result.output
    assert warning in result.stderr
    assert "stop_grace_seconds" not in home_config.read_text()


def test_repair_is_limited_to_the_settings_command(runner: _CliRunner, home_config: Path) -> None:
    home_config.write_text("[build]\nstop_grace_seconds = -1\n")

    result = runner.invoke(app, ["ps"])

    assert result.exit_code == 2, result.output
    assert "Invalid bakar config" in result.stderr


def test_refused_value_in_old_config_is_not_written(runner: _CliRunner, home_config: Path) -> None:
    home_config.write_text("[build]\nnproc = 4\n")

    result = runner.invoke(app, ["settings", "set", "build.mold_mode", "typo"])

    assert result.exit_code == 2, result.output
    after = home_config.read_text()
    assert "config_version = 4" in after
    assert "mold_mode" not in after


class _Answer:
    def __init__(self, answer: str) -> None:
        self._answer = answer

    def ask(self) -> str:
        return self._answer


def _script_preset_wizard(monkeypatch: pytest.MonkeyPatch, on_prompt: Callable[[], None] = lambda: None) -> None:
    answers = iter(["generic", "new", "kas.yml", "qemux86-64", "img"])

    def prompt(*_args: object, **_kwargs: object) -> _Answer:
        on_prompt()
        return _Answer(next(answers))

    monkeypatch.setattr(presets_cmd, "_is_tty", lambda: True)
    for kind in ("select", "text", "path"):
        monkeypatch.setattr(presets_cmd.questionary, kind, prompt)


_ONE_PRESET = (
    "config_version = 4\n[build]\nstop_grace_seconds = 5\n"
    '[[presets]]\nname = "old"\nfamily = "generic"\nkas_yaml = "a.yml"\n'
)


@pytest.mark.parametrize(
    "argv",
    [
        ["settings", "set", "defaults.nxp.machine", "imx95-var-dart"],
        ["settings", "unset", "build.stop_grace_seconds"],
        ["presets", "add"],
        ["presets", "remove", "old"],
    ],
)
def test_unwritable_config_write_exits_naming_the_file(
    runner: _CliRunner, home_config: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    home_config.write_text(_ONE_PRESET)
    # A directory where the lock file goes fails the write for any user, root included.
    home_config.with_name(home_config.name + ".lock").mkdir()
    _script_preset_wizard(monkeypatch)

    result = runner.invoke(app, argv)

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert f"Cannot write {home_config}:" in result.stderr
    assert home_config.read_text() == _ONE_PRESET


@pytest.mark.parametrize(("argv", "prompts"), [(["presets", "add"], 5), (["presets", "remove", "old"], 0)])
def test_preset_writes_lock_after_the_prompts(
    runner: _CliRunner, home_config: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str], prompts: int
) -> None:
    home_config.write_text(_ONE_PRESET)
    events: list[str] = []
    _script_preset_wizard(monkeypatch, lambda: events.append("prompt"))
    real_lock, real_dump = user_config.settings_lock, presets_cmd._dump_raw

    @contextmanager
    def lock(path: Path) -> Generator[None]:
        with real_lock(path):
            events.append("lock")
            yield
            events.append("unlock")

    def dump(path: Path, data: dict[str, object]) -> None:
        events.append("write")
        real_dump(path, data)

    monkeypatch.setattr(presets_cmd, "settings_lock", lock)
    monkeypatch.setattr(presets_cmd, "_dump_raw", dump)

    result = runner.invoke(app, argv)

    assert result.exit_code == 0, result.output
    assert events == [*["prompt"] * prompts, "lock", "write", "unlock"]
