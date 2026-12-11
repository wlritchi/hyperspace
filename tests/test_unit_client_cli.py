"""The top-level options of the `hyperspace` command."""

import pytest

from hyperspace_client import cli, launcher


@pytest.mark.parametrize(("version", "shown"), [("1.2.3", "1.2.3"), (None, "unknown")])
def test_version(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    version: str | None,
    shown: str,
) -> None:
    monkeypatch.setattr(launcher, "installed_version", lambda: version)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out == f"hyperspace {shown}\n"
