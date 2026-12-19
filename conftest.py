"""Pytest configuration: TEMPESENSE_BLOCK_NETWORK=1 blocks outbound network for the whole run (CI sets it)."""

import contextlib
import os

import pytest

from network_guard import network_blocked

_guard = contextlib.ExitStack()


def pytest_configure(config):
    if os.getenv("TEMPESENSE_BLOCK_NETWORK") != "1":
        return
    if os.getenv("TEMPESENSE_LIVE_TESTS") == "1":
        raise pytest.UsageError("TEMPESENSE_BLOCK_NETWORK=1 and TEMPESENSE_LIVE_TESTS=1 cannot be combined")
    _guard.enter_context(network_blocked())


def pytest_unconfigure(config):
    _guard.close()
