from __future__ import annotations

import sys
from pathlib import Path


def _attach_parent_console_if_needed() -> None:
    """Attach to the caller's console when a GUI-subsystem EXE runs --cli unredirected."""
    if sys.platform != "win32":
        return
    if sys.stdout is not None and sys.stderr is not None:
        return
    import ctypes

    if not ctypes.windll.kernel32.AttachConsole(-1):
        return
    if sys.stdout is None:
        sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
    if sys.stderr is None:
        sys.stderr = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)


def _flush_cli_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "flush"):
            try:
                stream.flush()
            except OSError:
                pass


def _run() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "--cli":
        _attach_parent_console_if_needed()
        try:
            from wechat_exporter.agent_cli import main as cli_main

            return cli_main(sys.argv[2:])
        finally:
            _flush_cli_streams()
    if len(sys.argv) == 3 and sys.argv[1] == "--apply-update":
        from wechat_exporter.updater import run_helper

        return run_helper(Path(sys.argv[2]))
    if len(sys.argv) >= 2 and sys.argv[1] in {
        "--self-test",
        "--self-test-offline",
    }:
        if len(sys.argv) != 3:
            return 2
        from wechat_exporter.selftest import run_packaged_self_test

        run_packaged_self_test(
            Path(sys.argv[2]),
            check_environment=sys.argv[1] == "--self-test",
        )
        return 0

    from wechat_exporter.gui import main

    main()
    return 0


if __name__ == "__main__":
    raise SystemExit(_run())
