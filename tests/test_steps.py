import pytest

from ps4_console_mcp.steps import MAX_STEPS, Step, parse_steps


def test_every_form():
    assert parse_steps(
        ["cross", "DOWN*2", "L1+r1", "wait", "wait0.5", "hold:PS:1.5", "stick:Right:-1:0.5:2"]
    ) == [
        Step(0.1, ("CROSS",)),
        Step(0.1, ("DOWN",)),
        Step(0.1, ("DOWN",)),
        Step(0.1, ("L1", "R1")),
        Step(1.0),
        Step(0.5),
        Step(1.5, ("PS",)),
        Step(2.0, stick="right", point=(-1.0, 0.5)),
    ]


@pytest.mark.parametrize(
    "steps",
    [
        "UP",
        [1],
        [""],
        ["JUMP"],
        ["UP+UP"],
        ["UP+"],
        ["UP*0"],
        ["UP*nan"],
        ["waitnan"],
        ["wait61"],
        ["wait-1"],
        ["hold:PS"],
        ["hold:PS:inf"],
        ["hold:PS:31"],
        ["stick:up:0:0:1"],
        ["stick:left:2:0:1"],
        ["UP"] * (MAX_STEPS + 1),
        ["UP*30", "UP*30"],
    ],
)
def test_refused(steps):
    with pytest.raises(ValueError):
        parse_steps(steps)
