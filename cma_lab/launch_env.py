"""Load narrowly scoped runtime settings before executing a scheduled script."""
from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping

NTFY_KEYS = ("SPY_NTFY_TOPIC", "SPY_NTFY_SERVER", "SPY_NTFY_TOKEN")
LOADED_MARKER = "SPY_NTFY_ENV_LOADED"


def build_environment(base: Mapping[str, str], lookup: Callable[[str], str | None]) -> dict[str, str]:
    """Copy only configured ntfy settings from the project's config accessor."""
    env = dict(base)
    for key in NTFY_KEYS:
        value = lookup(key)
        if value:
            env[key] = value
    env[LOADED_MARKER] = "1"
    return env


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print("usage: launch_env.py SCRIPT [ARGS...]", file=sys.stderr)
        return 2

    from lab import lab_env

    env = build_environment(os.environ, lab_env)
    os.execvpe(argv[0], argv, env)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())