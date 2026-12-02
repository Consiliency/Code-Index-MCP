"""Controls for the local version probe and open record boundary."""

import pytest

from scripts.collect_mcp_client_progress import parse_version


@pytest.mark.parametrize(
    "output",
    [
        "fixture version 2.1.331",
        "2.1.331 (Other Client)\n",
        "2.1.331 (Claude Code)\nMEASURE_RAW_SENTINEL",
        "",
    ],
)
def test_version_probe_excludes_unexpected_output(output: str) -> None:
    assert parse_version(output) is None


def test_version_probe_accepts_named_client() -> None:
    assert parse_version("2.1.331 (Claude Code)\n") == "2.1.331"
