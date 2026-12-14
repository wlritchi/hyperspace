"""The top-level options of the `hyperspace` command."""

import io

import pytest

from hyperspace_client import cli, launch_common


@pytest.mark.parametrize(("version", "shown"), [("1.2.3", "1.2.3"), (None, "unknown")])
def test_version(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    version: str | None,
    shown: str,
) -> None:
    monkeypatch.setattr(launch_common, "installed_version", lambda: version)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out == f"hyperspace {shown}\n"


def test_launch_prompt_from_argument_or_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    parser = cli.build_parser()
    assert cli._launch_prompt(parser.parse_args(["launch", "hello"])) == "hello"  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(
        cli.sys, "stdin", io.StringIO("line one\nline 'two' and \"three\"\n")
    )
    assert (
        cli._launch_prompt(parser.parse_args(["launch", "--stdin"]))  # pyright: ignore[reportPrivateUsage]
        == "line one\nline 'two' and \"three\""
    )


@pytest.mark.parametrize(
    ("argv", "stdin", "message"),
    [
        (["launch"], "", "a prompt is required"),
        (["launch", "--stdin"], "", "a prompt is required"),
        (["launch", "--stdin"], "   \n\t\n", "a prompt is required"),
        (["launch", "--stdin", "hello"], "from stdin", "not both"),
    ],
)
def test_launch_prompt_errors(
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    stdin: str,
    message: str,
) -> None:
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(stdin))
    args = cli.build_parser().parse_args(argv)
    with pytest.raises(cli.Exit) as exc:
        cli._launch_prompt(args)  # pyright: ignore[reportPrivateUsage]
    assert exc.value.code == 1
    assert message in exc.value.message
