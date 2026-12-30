"""Coverage for the bakar entry-point error interceptor (cli.main).

These tests invoke ``bakar.cli.main`` directly with ``sys.argv``
monkeypatched, so the actual entry-point path is exercised end-to-end
(no ``CliRunner``). Each test asserts both the return code and the
absence of Rich box-drawing characters in stderr, proving the
interceptor short-circuited before Typer's rich_utils panel formatter
could render.
"""

from __future__ import annotations

import sys
from typing import Any

import pytest

from bakar.cli import main

pytestmark = pytest.mark.unit


def test_main_unknown_option_returns_exit_code_2_and_no_panel(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A typo'd option produces plain stderr - no Rich box-drawing characters."""
    monkeypatch.setattr(sys, "argv", ["bakar", "--no-such-option"])
    rc = main()
    captured = capsys.readouterr()
    assert rc == 2, captured.err
    assert "Error:" in captured.err
    # The box character `╭` is what Typer's Rich panel formatter emits. Its absence
    # proves the interceptor short-circuited before rich_utils could render the panel.
    assert "╭" not in captured.err
    assert "╰" not in captured.err


def test_main_unexpected_extra_argument_returns_2(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Two extra positionals after ``hashserv status kas.yml`` trip UsageError."""
    monkeypatch.setattr(
        sys,
        "argv",
        ["bakar", "hashserv", "status", "kas.yml", "second-extra"],
    )
    rc = main()
    captured = capsys.readouterr()
    assert rc == 2, captured.err
    assert "Error:" in captured.err
    assert "╭" not in captured.err
    assert "╰" not in captured.err


def test_main_returns_0_on_normal_help(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``bakar --help`` exits cleanly via the typer.Exit branch."""
    monkeypatch.setattr(sys, "argv", ["bakar", "--help"])
    rc = main()
    assert rc == 0


def test_main_returns_exit_code_from_typer_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``settings get`` on an unknown key raises typer.Exit(2); interceptor surfaces 2."""
    monkeypatch.setattr(sys, "argv", ["bakar", "settings", "get", "no.such.key"])
    rc = main()
    assert rc == 2


def test_main_buildtools_missing_returns_1_clean(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A BuildtoolsMissingError (host-mode inspection on a stock host) surfaces as a
    plain 'Error:' with rc 1, not a raw traceback."""
    import bakar.cli as cli_mod
    from bakar.steps.kas_env import BuildtoolsMissingError

    def _raise(**_kw: Any) -> int:
        raise BuildtoolsMissingError("buildtools-extended toolchain not found; set BAKAR_BUILDTOOLS_DIR")

    monkeypatch.setattr(cli_mod, "app", _raise)
    monkeypatch.setattr(sys, "argv", ["bakar", "getvar", "FOO"])
    rc = main()
    captured = capsys.readouterr()
    assert rc == 1, captured.err
    assert "Error:" in captured.err
    assert "buildtools-extended" in captured.err
    assert "╭" not in captured.err


def test_main_network_state_dir_error_returns_1_clean(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A NetworkStateDirError (hashserv/prserv state dir on NFS) surfaces as a
    plain 'Error:' with rc 1, not a raw traceback.

    ``_build_env`` (``bakar.steps.kas_build``) raises this from deep inside
    ``hashserv.ensure_running``/``prserv.ensure_running`` - reachable via
    ``run_build``/``run_shell_live`` through ``kas_pty._run_pty_with_ui``, and
    directly via ``run_shell_capture``/``run_shell`` - so no single launcher-
    level try/except is uniform enough to catch it; this interceptor is."""
    import bakar.cli as cli_mod
    from bakar.hashserv import NetworkStateDirError

    def _raise(**_kw: Any) -> int:
        raise NetworkStateDirError(
            "hashserv state directory /work/.bakar is on nfs; "
            "set [build] bb_hashserve to the central hashserv, or point sstate_dir at local disk"
        )

    monkeypatch.setattr(cli_mod, "app", _raise)
    monkeypatch.setattr(sys, "argv", ["bakar", "bitbake", "core-image-minimal"])
    rc = main()
    captured = capsys.readouterr()
    assert rc == 1, captured.err
    assert "Error:" in captured.err
    assert "hashserv state directory" in captured.err
    assert "╭" not in captured.err


class TestTerminalExceptionsReadFromPublicNames:
    """Abort/Exit must resolve without touching ``typer._click.exceptions``.

    That vendored module exists on typer >= 0.26 but stopped defining ``Abort``
    and ``Exit``, so reading them through the shim raised ``AttributeError``
    while evaluating the ``except`` clause - on every clean exit, ``--help``
    included. Each test below blanks those two names off the shim and asserts
    the interceptor still works, which fails against the old code on any typer
    version rather than only on the one that ships the stripped module.
    """

    @pytest.fixture
    def _shim_without_abort_and_exit(self, monkeypatch: pytest.MonkeyPatch):
        from types import SimpleNamespace

        import bakar.cli as cli_mod

        real = cli_mod._click_exc
        monkeypatch.setattr(
            cli_mod,
            "_click_exc",
            SimpleNamespace(UsageError=real.UsageError, ClickException=real.ClickException),
        )

    @staticmethod
    def _app_raising(exc: BaseException):
        def _raise(**_kw: Any) -> int:
            raise exc

        return _raise

    def test_help_exits_zero(
        self,
        _shim_without_abort_and_exit: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(sys, "argv", ["bakar", "--help"])
        assert main() == 0

    def test_abort_reports_1_without_traceback(
        self,
        _shim_without_abort_and_exit: None,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import typer

        import bakar.cli as cli_mod

        monkeypatch.setattr(cli_mod, "app", self._app_raising(typer.Abort()))
        monkeypatch.setattr(sys, "argv", ["bakar", "doctor"])
        rc = main()
        captured = capsys.readouterr()
        assert rc == 1
        assert "Aborted." in captured.out + captured.err

    def test_typer_exit_surfaces_its_code(
        self,
        _shim_without_abort_and_exit: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import typer

        import bakar.cli as cli_mod

        monkeypatch.setattr(cli_mod, "app", self._app_raising(typer.Exit(3)))
        monkeypatch.setattr(sys, "argv", ["bakar", "doctor"])
        assert main() == 3


class TestGlobalCallbackPublishesModuleState:
    """The ``@app.callback()`` shim must still publish its flags on the options object.

    Readers resolve the published ``_GLOBAL_OPTIONS`` on ``bakar.commands._app`` at
    call time (the ``global_*()`` helpers in commands/_global_flags.py), so a
    callback that carries the values without publishing them leaves every reader
    on its import-time default.
    """

    @pytest.fixture(autouse=True)
    def _restore(self):
        import bakar.commands._app as state

        saved = state._GLOBAL_OPTIONS
        try:
            yield
        finally:
            state._GLOBAL_OPTIONS = saved

    @staticmethod
    def _invoke(*args: str):
        from typer.testing import CliRunner

        import bakar.cli  # noqa: F401 - registers every subcommand on the shared app
        import bakar.commands._app as state

        result = CliRunner().invoke(state.app, [*args, "doctor", "--help"])
        assert result.exit_code == 0, result.output
        return state._GLOBAL_OPTIONS

    def test_sccache_flags_land_on_module_globals(self) -> None:
        opts = self._invoke("--sccache-dist", "--sccache-scheduler", "http://localhost:10600")
        assert opts.sccache_dist is True
        assert opts.sccache_scheduler == "http://localhost:10600"

    def test_output_mode_override_lands_on_module_global(self) -> None:
        from bakar.commands._global_flags import global_output_mode_override
        from bakar.output_mode import OutputMode

        self._invoke("--plain")
        assert global_output_mode_override() is OutputMode.PLAIN

    def test_remaining_globals_land_on_module_globals(self) -> None:
        opts = self._invoke("--hide-doctor-report", "--no-scope", "--mold")
        assert opts.hide_doctor_report is True
        assert opts.no_scope is True
        assert opts.mold is True

    @pytest.mark.parametrize(
        ("flag", "name"),
        [
            ("--hide-doctor-report", "hide_doctor_report"),
            ("--no-scope", "no_scope"),
            ("--mold", "mold"),
            ("--mold-baseline", "mold_baseline"),
            ("--mold-global", "mold_global"),
        ],
    )
    def test_one_boolean_global_at_a_time(self, flag: str, name: str) -> None:
        """Exactly one flag set, so a transposition between two of them fails.

        The test above passes three flags together and asserts all three are
        True, which reads the same whichever way two of them are swapped. It
        also never touched ``mold_baseline`` or ``mold_global`` at all, so
        publishing ``mold_baseline = opts.mold_global`` passed the whole suite
        while ``bakar --mold-global`` selected the bfd-baseline arm of
        ``apply_mold_overrides`` instead of the global-mold arm.
        """
        others = ["hide_doctor_report", "no_scope", "mold", "mold_baseline", "mold_global"]
        opts = self._invoke(flag)

        for other in others:
            want = other == name
            assert getattr(opts, other) is want, (
                f"passing {flag} should set only {name}: {other} is {getattr(opts, other)!r}"
            )

    def test_startup_hooks_still_populate_presets_and_vendors(self) -> None:
        self._invoke()
        import bakar.commands._app as state

        assert state._PRESETS is not None
        assert state._VENDORS is not None
        assert state._USER_CONFIG is not None


def test_invalid_user_config_error_quotes_input_verbatim(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    user_config_file,
) -> None:
    """Rich markup in the diagnostic must not swallow the quoted ``[build]``."""
    import bakar.commands._app as app_state

    monkeypatch.setattr(app_state, "_VENDORS", None)
    monkeypatch.setattr(app_state, "_PRESETS", None)
    user_config_file.write_text('build = "x"\n')
    monkeypatch.setattr(sys, "argv", ["bakar", "settings", "get", "no.such.key"])
    rc = main()
    captured = capsys.readouterr()
    assert rc == 2, captured.err
    # Rich wraps long lines at the terminal width; compare on unwrapped text.
    assert "section '[build]'" in " ".join((captured.err + captured.out).split())


@pytest.mark.parametrize(
    ("loader", "message"),
    [
        ("load_vendors", "vendors.toml: section '[vendor]' must be a table"),
        ("load_presets", "config.toml: preset '[foo]' is [/bad] markup-like"),
    ],
)
def test_invalid_vendors_and_presets_error_keep_brackets(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    loader: str,
    message: str,
) -> None:
    import bakar.commands._app as app_state

    def boom(*_args: Any, **_kwargs: Any) -> list:
        raise ValueError(message)

    monkeypatch.setattr(app_state, "_VENDORS", None)
    monkeypatch.setattr(app_state, "_PRESETS", None)
    monkeypatch.setattr(app_state, loader, boom)
    monkeypatch.setattr(sys, "argv", ["bakar", "settings", "get", "no.such.key"])
    rc = main()
    captured = capsys.readouterr()
    assert rc == 2, captured.err
    assert message in " ".join((captured.err + captured.out).split())


def _flat(captured: pytest.CaptureFixture[str]) -> str:
    out = captured.readouterr()
    return " ".join((out.err + out.out).split())


def test_usage_error_keeps_bracketed_option_text(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A usage error naming ``--bad[/x]`` must not raise MarkupError."""
    monkeypatch.setattr(sys, "argv", ["bakar", "status", "--bad[/x]"])
    rc = main()
    assert rc == 2
    assert "--bad[/x]" in _flat(capsys)


@pytest.mark.parametrize("command", ["build", "shell"])
def test_missing_kas_yaml_with_brackets_prints_path_without_traceback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path,
    command: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["bakar", command, "no[/x].yml"])
    rc = main()
    assert rc == 2
    assert "no[/x].yml" in _flat(capsys)


def test_unparseable_kas_yaml_message_escapes_path(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path,
) -> None:
    import typer

    from bakar.commands._workspace import _dispatch_from_yaml

    path = tmp_path / "we[red]ird.yml"
    path.write_text("")
    monkeypatch.setenv("COLUMNS", "500")
    with pytest.raises(typer.Exit):
        _dispatch_from_yaml(path)
    flat = _flat(capsys)
    assert "we[red]ird.yml" in flat
    assert "Could not parse" in flat


def test_error_message_with_brackets_prints_verbatim(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from bakar import cli

    def boom(*_a: Any, **_k: Any) -> int:
        raise cli.BuildtoolsMissingError("missing [build] and [/x] tool")

    monkeypatch.setattr(cli, "app", boom)
    rc = main()
    assert rc == 1
    assert "missing [build] and [/x] tool" in _flat(capsys)


def _main_raising(monkeypatch: pytest.MonkeyPatch, exc: Exception) -> int:
    from bakar import cli

    def _raise(**_kw: Any) -> int:
        raise exc

    monkeypatch.setattr(cli, "app", _raise)
    monkeypatch.setattr(sys, "argv", ["bakar", "doctor"])
    return main()


def test_kas_config_error_prints_every_line_whole(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from bakar.kas_errors import KasConfigError

    lines = ["kas could not prepare the configuration", "commit " + "a b " * 74 + "end!", "keep [brackets] :bug: 1.2"]
    assert len(lines[1]) == 307
    rc = _main_raising(monkeypatch, KasConfigError("\n".join(lines)))
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.err == "Error: " + "\n".join(lines) + "\n"
    assert captured.out == ""


def test_kas_config_error_strips_control_characters_and_passwords(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from bakar.kas_errors import KasConfigError

    # A colour sequence right before the scheme must not hide the password from the mask.
    message = "\x1b[31mhttps://user:hunter2@host/repo\x1b[0m\x07\nsecond\x1b]0;title\x07 line\u202e"
    error = KasConfigError(message, summary=message)
    rc = _main_raising(monkeypatch, error)
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.err == "Error: https://***@host/repo\nsecond line\n"
    assert "hunter2" not in str(error) + error.summary


def test_kas_config_error_runtime_error_still_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="a mistake in the program"):
        _main_raising(monkeypatch, RuntimeError("a mistake in the program"))


def test_kas_config_error_summary_is_one_clean_bounded_line() -> None:
    from bakar.kas_errors import KasConfigError

    message = "\x1b[31mfirst\x1b[0m\nsecond " + "x" * 300 + "\nthird"
    error = KasConfigError(message)
    assert isinstance(error, RuntimeError)
    assert error.summary.startswith("first second x")
    assert "\n" not in error.summary
    assert "\x1b" not in error.summary
    assert len(error.summary) <= 200
    assert str(error).splitlines()[2] == "third"
    assert KasConfigError(message, summary="short\nsummary").summary == "short summary"


def test_kas_config_error_whole_keeps_the_complete_text_in_the_summary() -> None:
    from bakar.kas_errors import KasConfigError

    message = "repair these:\n" + "\n".join(f"repository {n}: https://u:hunter2@host/{n}" for n in range(20))
    error = KasConfigError(message, summary="ignored", whole=True)
    assert error.summary == str(error)
    assert error.summary == message.replace("u:hunter2", "***")


@pytest.mark.parametrize(
    "content",
    [
        b"[build\n",
        b'[build]\nccache = "yes"\n',
        b"[defaults.generic]\nmachine = 3\n",
        b'build = "x"\n',
        b"\xff\xfe\n",
    ],
    ids=["toml", "type", "generic", "not-a-table", "not-utf8"],
)
def test_settings_file_error_is_one_line(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path,
    content: bytes,
) -> None:
    from bakar import cli
    from bakar.workspace_config import load_workspace_config

    workspace = tmp_path / "we[red]ird:bug:"
    workspace.mkdir()
    (workspace / ".bakar.toml").write_bytes(content)
    monkeypatch.setattr(cli, "app", lambda **_kw: load_workspace_config(workspace))
    rc = main()
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == ""
    assert captured.err.startswith(f"Error: {workspace / '.bakar.toml'}: ")
    assert captured.err.count("\n") == 1
