"""The top-level options of the `hyperspace` command."""

import io
from pathlib import Path

import pytest

from hyperspace_client import cli, launch_common
from hyperspace_protocol import MAX_LAUNCH_PROMPT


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
        (["launch", "--brief-file", "missing", "hello"], "", "only one"),
        (["launch", "--brief-file", "missing", "--stdin"], "", "only one"),
        (["launch", "--brief-file", "missing"], "", "cannot read brief file"),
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


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"", "a prompt is required"),
        (b" \r\n\t", "a prompt is required"),
        (b"private\xff", "UTF-8"),
        (b"private\x00", "no NUL"),
        (b"x" * (MAX_LAUNCH_PROMPT + 1), "at most"),
        ("é".encode() * (MAX_LAUNCH_PROMPT // 2 + 1), "at most"),
    ],
)
def test_invalid_brief_file(tmp_path: Path, content: bytes, message: str) -> None:
    path = tmp_path / "brief"
    path.write_bytes(content)
    args = cli.build_parser().parse_args(["launch", "--brief-file", str(path)])
    with pytest.raises(cli.Exit) as exc:
        cli._launch_prompt(args)  # pyright: ignore[reportPrivateUsage]
    assert exc.value.code == 1
    assert message in exc.value.message
    assert "private" not in exc.value.message


def test_brief_file_at_prompt_limit(tmp_path: Path) -> None:
    path = tmp_path / "brief"
    prompt = "x" * MAX_LAUNCH_PROMPT
    path.write_bytes(prompt.encode() + b"\r\n\r\n")
    args = cli.build_parser().parse_args(["launch", "--brief-file", str(path)])
    assert cli._launch_prompt(args) == prompt  # pyright: ignore[reportPrivateUsage]
