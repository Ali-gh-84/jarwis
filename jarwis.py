"""JARVIS launcher.

The whole implementation used to live in this file (5,400 lines: about 2,190 lines of
active code plus three commented-out earlier versions). Phase 1 moved the active code
into the ``jarvis`` package and kept this entry point so the existing command still
works:

    python jarwis.py

The previous file - including the commented-out terminal, voice and minimal versions -
is preserved untouched at ``legacy/jarwis_v1_all_versions.py.txt``.

Module map:

    jarvis/config/settings.py   configuration (timeouts, auth, typing strategy)
    jarvis/core/                result envelope, errors, logging, validation,
                                windows, verification, executor
    jarvis/tools/               application discovery, computer control, tool specs
    jarvis/agent.py             model loop, bounded tool rounds, failure reporting
    jarvis/telegram_bot.py      Telegram transport and authorization
    jarvis/main.py              composition root
"""

try:
    from jarvis.main import main
except ModuleNotFoundError as exc:  # pragma: no cover - clearer message for users
    raise SystemExit(
        f"JARVIS dependencies are missing ({exc}).\n"
        "Activate the virtual environment and install them:\n"
        "    .\\venv\\Scripts\\activate\n"
        "    python -m pip install -r requirements.txt"
    ) from exc


if __name__ == "__main__":
    main()
