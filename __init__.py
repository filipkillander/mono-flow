"""Hermes package entry for the Mono-flow plugin.

Dashboard routes are discovered from ``dashboard/plugin_api.py``. This package
adds no agent tools or hooks; the agent-facing surface is the ``mono-flow`` CLI.
"""


def register(ctx):
    """The agent loader needs an entry point; the dashboard owns registration."""
