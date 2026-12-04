"""Additional CronValidator tests for description edge cases and error handling."""

from unittest.mock import patch

import pytest

from src.services.scheduler.cron_validator import CronValidator


def test_validate_reports_unexpected_errors():
    with patch("src.services.scheduler.cron_validator.croniter") as croniter_mock:
        croniter_mock.is_valid.side_effect = RuntimeError("croniter exploded")
        result = CronValidator.validate("* * * * *")

    assert result == {"is_valid": False, "error": "croniter exploded"}


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("* 5 * * *", "Every minute at hour 5"),
        ("0 0 */2 * *", "At minute 0 at hour 0 every 2 days"),
        ("0 0 1 JAN *", "At minute 0 at hour 0 on day 1 in month jan"),
        ("0 0 * * MON", "At minute 0 at hour 0 on weekday mon"),
        ("0 0 * 3 2", "At minute 0 at hour 0 in mar on tue"),
        ("0 0 * 13 9", "At minute 0 at hour 0"),
    ],
)
def test_describe_cron_builds_description(expression, expected):
    assert CronValidator._describe_cron(expression) == expected
