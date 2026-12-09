"""Durations, percentages and rates, written as `tc` writes them (S1 plan, section 5).

The models keep the text (`20ms`, `1%`, `20mbit`), which S2 passes to `tc netem`.
The functions below turn the text into numbers for the checks.
"""

import re
from typing import Annotated, Any

from pydantic import BeforeValidator, WithJsonSchema

_NUMBER = r"(?:\d+(?:\.\d*)?|\.\d+)"
_DURATION = re.compile(rf"^({_NUMBER})(us|ms|s)$")
_PERCENT = re.compile(rf"^({_NUMBER})%$")
_RATE = re.compile(rf"^({_NUMBER})(bit|kbit|mbit|gbit)$")
_ANY_CASE_RATE = re.compile(rf"^({_NUMBER})(bit|kbit|mbit|gbit)$", re.IGNORECASE)
_BYTE_RATE = re.compile(rf"^({_NUMBER})([kmg]?bps)$", re.IGNORECASE)

_MS_PER = {"us": 0.001, "ms": 1.0, "s": 1000.0}
_BIT_PER = {"bit": 1.0, "kbit": 1e3, "mbit": 1e6, "gbit": 1e9}
_BYTE_UNITS = {  # tc's byte rates, and the bit rate that was probably meant
    "bps": ("bytes", "bit"),
    "kbps": ("kilobytes", "kbit"),
    "mbps": ("megabytes", "mbit"),
    "gbps": ("gigabytes", "gbit"),
}


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def duration_ms(text: str) -> float:
    """'20ms' -> 20.0, '1.5s' -> 1500.0, '500us' -> 0.5."""
    match = _DURATION.match(text)
    if not match:
        raise ValueError(f"{text!r} is not a duration")
    return float(match.group(1)) * _MS_PER[match.group(2)]


def percent(text: str) -> float:
    """'1%' -> 1.0."""
    match = _PERCENT.match(text)
    if not match:
        raise ValueError(f"{text!r} is not a percentage")
    return float(match.group(1))


def rate_bit_s(text: str) -> float:
    """'20mbit' -> 20e6 bits per second."""
    match = _RATE.match(text)
    if not match:
        raise ValueError(f"{text!r} is not a rate")
    return float(match.group(1)) * _BIT_PER[match.group(2)]


def _check_duration(value: Any) -> Any:
    if _is_number(value):
        raise ValueError(
            f"{value} needs a unit, as tc writes it: {value}ms, {value}s or {value}us"
        )
    if not isinstance(value, str) or not _DURATION.match(value):
        raise ValueError(
            f"{value!r} is not a duration; write it as tc does: 20ms, 1.5s or 500us"
        )
    return value


def _check_percent(value: Any) -> Any:
    if _is_number(value):
        raise ValueError(f"{value} needs a percent sign: {value}%")
    if not isinstance(value, str) or not _PERCENT.match(value):
        raise ValueError(f"{value!r} is not a percentage; write it as 0% to 100%")
    if percent(value) > 100:
        raise ValueError(f"{value} is more than 100%")
    return value


def _check_rate(value: Any) -> Any:
    if _is_number(value):
        raise ValueError(
            f"{value} needs a unit, as tc writes it: {value}kbit, {value}mbit or {value}gbit"
        )
    if isinstance(value, str):
        byte_rate = _BYTE_RATE.match(value)
        if byte_rate:
            number, unit = byte_rate.groups()
            bytes_name, bit_unit = _BYTE_UNITS[unit.lower()]
            raise ValueError(
                f"tc reads {value!r} as {bytes_name} per second; for bits write {number}{bit_unit}"
            )
        if _RATE.match(value):
            if rate_bit_s(value) <= 0:
                raise ValueError("a rate must be more than 0")
            return value
        if _ANY_CASE_RATE.match(value):
            raise ValueError(
                f"write the unit in lowercase, as tc does: {value.lower()}"
            )
    raise ValueError(
        f"{value!r} is not a rate; write it as tc does: 500kbit, 20mbit or 1gbit"
    )


Duration = Annotated[
    str,
    BeforeValidator(_check_duration),
    WithJsonSchema(
        {"type": "string", "pattern": _DURATION.pattern, "examples": ["20ms", "1.5s"]}
    ),
]
Percent = Annotated[
    str,
    BeforeValidator(_check_percent),
    WithJsonSchema(
        {"type": "string", "pattern": _PERCENT.pattern, "examples": ["1%", "0.5%"]}
    ),
]
Rate = Annotated[
    str,
    BeforeValidator(_check_rate),
    WithJsonSchema(
        {"type": "string", "pattern": _RATE.pattern, "examples": ["500kbit", "20mbit"]}
    ),
]
