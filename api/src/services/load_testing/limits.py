"""Hard limits on the load a tenant can generate from the platform's workers.

Load tests run from shared infrastructure against a host the tenant only names, so the volume is
capped here. The same check runs when a test is saved and again when the k6 script is generated,
so a configuration stored before (or around) the API check cannot exceed the caps either.
"""

import re
from typing import Any

MAX_VUS = 500
MAX_STAGES = 20
MAX_TOTAL_DURATION_SECONDS = 30 * 60
MAX_THINK_TIME_MS = 10 * 60 * 1000
MAX_CONCURRENT_RUNS_PER_TENANT = 2

# The generated script only supports a staged VU ramp. Arrival-rate executors read a stage target
# as requests per second, which the VU cap would not bound.
ALLOWED_EXECUTORS = frozenset({"ramping-vus"})

DEFAULT_STAGES = (
    {"duration": "30s", "target": 10},
    {"duration": "1m", "target": 50},
    {"duration": "30s", "target": 0},
)

_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h|d)")
_DURATION = re.compile(r"(?:\d+(?:\.\d+)?(?:ms|s|m|h|d))+")
_UNIT_SECONDS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration_seconds(value: Any) -> float:
    """Seconds in a k6 duration such as '30s', '1m30s' or '500ms'. Anything else is refused."""
    if not isinstance(value, str) or not _DURATION.fullmatch(value):
        raise ValueError(f"Invalid duration {value!r}: use values like '30s', '5m' or '1m30s'")
    return sum(float(number) * _UNIT_SECONDS[unit] for number, unit in _DURATION_PART.findall(value))


def _bounded_int(value: Any, name: str, minimum: int, maximum: int) -> int:
    # bool is an int in Python; a string like "1;evil()" must not reach the script either.
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be a whole number")
    if value < minimum or value > maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def validate_load_config(load_config: dict[str, Any] | None) -> dict[str, Any]:
    """Return *load_config* with defaults filled in, or raise ValueError if it exceeds a cap."""
    if load_config is None:
        load_config = {}
    if not isinstance(load_config, dict):
        raise ValueError("load_config must be an object")
    config = dict(load_config)

    executor = config.get("executor", "ramping-vus")
    if executor not in ALLOWED_EXECUTORS:
        raise ValueError(f"Unsupported executor: only {', '.join(sorted(ALLOWED_EXECUTORS))} is available")
    config["executor"] = executor

    config["max_vus"] = _bounded_int(config.get("max_vus", 100), "max_vus", 1, MAX_VUS)

    stages = config.get("stages")
    if stages is None:
        stages = [dict(stage) for stage in DEFAULT_STAGES]
    if not isinstance(stages, list) or not stages:
        raise ValueError("stages must be a non-empty list")
    if len(stages) > MAX_STAGES:
        raise ValueError(f"A load test can have at most {MAX_STAGES} stages")
    total_seconds = 0.0
    clean_stages = []
    for stage in stages:
        if not isinstance(stage, dict):
            raise ValueError("Each stage must be an object with duration and target")
        target = _bounded_int(stage.get("target"), "Stage target", 0, MAX_VUS)
        total_seconds += parse_duration_seconds(stage.get("duration"))
        # Only these two keys are written to the script.
        clean_stages.append({"duration": stage["duration"], "target": target})
    if total_seconds > MAX_TOTAL_DURATION_SECONDS:
        raise ValueError(f"Total test duration must not exceed {MAX_TOTAL_DURATION_SECONDS // 60} minutes")
    config["stages"] = clean_stages

    if config.get("duration") is not None and parse_duration_seconds(config["duration"]) > MAX_TOTAL_DURATION_SECONDS:
        raise ValueError(f"Total test duration must not exceed {MAX_TOTAL_DURATION_SECONDS // 60} minutes")

    think_min = _bounded_int(config.get("think_time_min_ms", 1000), "think_time_min_ms", 0, MAX_THINK_TIME_MS)
    think_max = _bounded_int(config.get("think_time_max_ms", 3000), "think_time_max_ms", 0, MAX_THINK_TIME_MS)
    if think_max < think_min:
        raise ValueError("think_time_max_ms must not be lower than think_time_min_ms")
    config["think_time_min_ms"] = think_min
    config["think_time_max_ms"] = think_max
    return config
