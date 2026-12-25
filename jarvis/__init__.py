"""JARVIS - local Windows computer assistant.

Phase 1 (reliability) package layout:

    jarvis/
      config/settings.py   single source of truth for configuration
      core/result.py       the ToolResult envelope
      core/errors.py       typed error hierarchy with machine readable codes
      core/logger.py       structured JSONL logging + secret redaction
      core/validate.py     schema driven argument validation (no malformed input executes)
      core/windows.py      window enumeration / PID based matching / verified focus
      core/verifier.py     verification primitives
      core/executor.py     validate -> permission -> timeout -> retry -> verify -> log
      tools/discovery.py   Windows application discovery (bounded)
      tools/computer.py    computer control implementations
      tools/specs.py       declarative tool schemas (single source of truth for the LLM)
      agent.py             intent -> tool -> result -> verification -> final response
      telegram_bot.py      Telegram transport + authorization
      main.py              composition root

Nothing in this package may claim an action succeeded based on the model's decision
alone. Only a real tool result can mark an action as successful.
"""

__version__ = "0.2.0-phase1"
