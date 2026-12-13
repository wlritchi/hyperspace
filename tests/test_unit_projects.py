# vim: filetype=python
"""The rules of projects on a snapshot of rows: the stored project, the root
session, the shown project and `via`, `heir`, the counts, and the cycle
check (see "Model" in the projects spec)."""

from hyperspace_protocol import MAX_PROJECT_STEPS, ROOT
from projects import Graph, Node

H = "claude-code"


def n(sid: str, **fields: object) -> Node:
    return Node(H, sid, **fields)  # type: ignore[arg-type]


def test_the_default_project_is_the_origin_else_root() -> None:
    g = Graph(
        [n("a"), n("b", origin="a"), n("c", origin="gone")],
        None,
    )
    assert g.stored("a") == (ROOT, "default")
    assert g.stored("b") == ("a", "origin")
    # An origin that is not a session of the account gives `root`.
    assert g.stored("c") == (ROOT, "default")


def test_an_event_comes_before_the_origin() -> None:
    g = Graph([n("a"), n("p"), n("b", origin="a", project="p")], None)
    assert g.stored("b") == ("p", "event")
    assert g.shown("b") == ("p", None)


def test_a_continued_session_gets_the_stored_project_of_its_source() -> None:
    g = Graph(
        [
            n("p"),
            n("s", status="done", project="p", continued_in="s2"),
            n("s2"),
            n("t", status="done", origin="p", continued_in="t2"),
            n("t2", origin="other"),
            n("other"),
        ],
        None,
    )
    assert g.stored("s2") == ("p", "continued")
    # Rule 2 comes before the origin of the session itself.
    assert g.stored("t2") == ("p", "continued")
    assert g.shown("s2") == ("p", None)


def test_with_no_root_session_top_sessions_show_at_the_top_level() -> None:
    g = Graph([n("a"), n("b", origin="a")], None)
    assert g.root is None
    assert g.shown("a") == (None, None)
    assert g.shown("b") == ("a", None)
    assert g.under("a") == 1 and g.under("b") == 0


def test_root_resolves_to_the_root_session() -> None:
    g = Graph([n("r"), n("a"), n("b", project=ROOT)], "r")
    assert g.root == "r"
    assert g.shown("a") == ("r", None)
    assert g.shown("b") == ("r", None)
    assert g.shown("r") == (None, None)
    assert g.under("r") == 2


def test_the_root_session_ignores_its_stored_project() -> None:
    g = Graph([n("r", project="a"), n("a")], "r")
    assert g.shown("r") == (None, None)
    assert g.shown("a") == ("r", None)


def test_a_done_project_shows_its_sessions_under_the_next_open_project() -> None:
    g = Graph(
        [
            n("r"),
            n("p", origin="r"),
            n("q", status="done", origin="p"),
            n("s", origin="q"),
        ],
        "r",
    )
    assert g.shown("s") == ("p", "q")
    assert g.heir("q") == "p"
    assert g.under("p") == 1 and g.under("q") == 0


def test_two_done_ancestors() -> None:
    g = Graph(
        [
            n("p"),
            n("q1", status="done", origin="p"),
            n("q2", status="done", origin="q1"),
            n("s", origin="q2"),
        ],
        None,
    )
    # The tag names the stored project, not the last session on the path.
    assert g.shown("s") == ("p", "q2")


def test_a_done_project_that_continued_gives_its_sessions_to_the_new_session() -> None:
    g = Graph(
        [
            n("p", status="done", continued_in="p2"),
            n("p2"),
            n("s", origin="p"),
        ],
        None,
    )
    # Step 3 adds no tag.
    assert g.shown("s") == ("p2", None)
    assert g.heir("p") == "p2"


def test_a_continued_session_that_is_also_done_continues_again() -> None:
    g = Graph(
        [
            n("p", status="done", continued_in="p2"),
            n("p2", status="done", continued_in="p3"),
            n("p3"),
            n("s", origin="p"),
        ],
        None,
    )
    assert g.shown("s") == ("p3", None)


def test_a_continued_in_link_to_an_unknown_session_is_not_followed() -> None:
    g = Graph(
        [
            n("r"),
            n("p", status="done", continued_in="gone", origin="r"),
            n("s", origin="p"),
        ],
        "r",
    )
    assert g.shown("s") == ("r", "p")


def test_a_child_project_is_skipped() -> None:
    g = Graph(
        [n("p"), n("c", top_level=False, origin="p"), n("s", project="c")],
        None,
    )
    assert g.shown("s") == ("p", "c")


def test_a_purged_project_is_skipped() -> None:
    g = Graph([n("r"), n("s", project="purged")], "r")
    # A session that is not in the account has the default project `root`.
    assert g.shown("s") == ("r", "purged")


def test_a_purged_root_session_gives_no_root() -> None:
    g = Graph([n("a"), n("b", project=ROOT)], "purged")
    assert g.root is None
    assert g.shown("b") == (None, None)


def test_a_done_root_still_is_the_root_session() -> None:
    g = Graph(
        [n("r", status="done"), n("a"), n("p", origin="r"), n("s", origin="p")],
        "r",
    )
    assert g.root == "r"
    assert g.shown("a") == (None, None)
    # A root that is done adds no tag: the root row still shows.
    assert g.shown("p") == (None, None)
    assert g.shown("s") == ("p", None)
    assert g.heir("r") is None


def test_a_root_that_continued_is_represented_by_the_new_session() -> None:
    g = Graph(
        [n("r", status="done", continued_in="r2"), n("r2"), n("a")],
        "r",
    )
    assert g.root == "r2"
    assert g.shown("a") == ("r2", None)
    assert g.shown("r2") == (None, None)
    assert g.is_root("r") and g.is_root("r2")


def test_a_reopened_project_gets_its_sessions_back() -> None:
    rows = [n("p"), n("q", status="done", origin="p"), n("s", origin="q")]
    assert Graph(rows, None).shown("s") == ("p", "q")
    rows[1] = n("q", status="ready", origin="p")
    assert Graph(rows, None).shown("s") == ("q", None)


def test_a_cycle_in_the_rows_shows_the_session_at_the_top_level() -> None:
    # Writes cannot make a cycle, but a restore or a fork can.
    g = Graph(
        [
            n("a", status="done", project="b"),
            n("b", status="done", project="a"),
            n("s", project="a"),
        ],
        None,
    )
    assert g.shown("s") == (None, "a")


def test_a_cycle_through_the_session_itself() -> None:
    g = Graph([n("a", status="done", project="s"), n("s", project="a")], None)
    assert g.shown("s") == (None, "a")


def test_the_path_stops_after_the_step_limit() -> None:
    count = MAX_PROJECT_STEPS + 5
    rows = [n("top")]
    rows += [
        n(f"d{i}", status="done", project="top" if i == 0 else f"d{i - 1}")
        for i in range(count)
    ]
    rows.append(n("s", project=f"d{count - 1}"))
    g = Graph(rows, None)
    assert g.shown("s")[0] is None
    short = Graph(rows[:10] + [n("s", project="d8")], None)
    assert short.shown("s") == ("top", "d8")


def test_the_cycle_check() -> None:
    g = Graph(
        [n("r"), n("a"), n("b", project="a"), n("c", project="b"), n("x")],
        "r",
    )
    assert g.makes_cycle("a", "a")
    assert g.makes_cycle("a", "c")
    assert g.makes_cycle("b", "c")
    assert not g.makes_cycle("c", "a")
    assert not g.makes_cycle("a", "x")
    assert not g.makes_cycle("a", ROOT)
    # The path stops at the root session.
    assert not g.makes_cycle("a", "r")


def test_the_cycle_check_uses_the_default_projects() -> None:
    g = Graph([n("a"), n("b", origin="a")], None)
    assert g.makes_cycle("a", "b")


def test_counts_skip_children_done_sessions_and_the_root() -> None:
    g = Graph(
        [
            n("r"),
            n("a"),
            n("d", status="done"),
            n("c", top_level=False),
            n("b", origin="a"),
        ],
        "r",
    )
    assert g.under("r") == 1
    assert g.under("a") == 1
