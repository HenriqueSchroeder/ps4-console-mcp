"""Input sequences: `CROSS`, `DOWN*3`, `L1+R1`, `wait1.5`, `hold:PS:1.5`, `stick:left:0:-1:0.5`."""

import math
from dataclasses import dataclass

from .remoteplay.takion import BUTTONS

MAX_STEPS = 50
MAX_WAIT = 60.0
MAX_HOLD = 30.0
TAP_SECONDS = 0.1
HELP = (
    "BUTTON, BUTTON*times, BUTTON+BUTTON, waitSECONDS, hold:BUTTON:SECONDS, "
    "stick:left|right:X:Y:SECONDS; buttons: " + " ".join(BUTTONS)
)


@dataclass(frozen=True)
class Step:
    seconds: float
    buttons: tuple[str, ...] = ()
    stick: str | None = None
    point: tuple[float, float] = (0.0, 0.0)


def _number(text: str, low: float, high: float, step: str) -> float:
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not low <= value <= high:  # also refuses NaN
        raise ValueError(f"expected a number from {low:g} to {high:g} in step {step!r}")
    return value


def _buttons(text: str, step: str) -> tuple[str, ...]:
    names = tuple(text.upper().split("+"))
    if not set(names) <= BUTTONS.keys() or len(set(names)) != len(names):
        raise ValueError(f"unknown step {step!r}; use {HELP}")
    return names


def _parse(step: str) -> list[Step]:
    kind, *args = step.split(":")
    kind = kind.lower()
    if kind == "hold" and len(args) == 2:
        return [Step(_number(args[1], 0.05, MAX_HOLD, step), _buttons(args[0], step))]
    if kind == "stick" and len(args) == 4 and args[0].lower() in ("left", "right"):
        point = (_number(args[1], -1, 1, step), _number(args[2], -1, 1, step))
        return [Step(_number(args[3], 0.05, MAX_HOLD, step), stick=args[0].lower(), point=point)]
    if kind.startswith("wait") and not args:
        return [Step(_number(kind[4:] or "1", 0, MAX_WAIT, step))]
    name, star, times = step.partition("*")
    count = int(_number(times, 1, MAX_STEPS, step)) if star else 1
    return [Step(TAP_SECONDS, _buttons(name, step))] * count


def parse_steps(steps: object) -> list[Step]:
    if not isinstance(steps, list):
        raise ValueError("steps must be a list")
    parsed: list[Step] = []
    for raw in steps[: MAX_STEPS + 1]:
        if not isinstance(raw, str):
            raise ValueError(f"step must be a string: {raw!r}")
        parsed += _parse(raw.strip())
    if len(parsed) > MAX_STEPS:
        raise ValueError(f"at most {MAX_STEPS} steps per call")
    return parsed
