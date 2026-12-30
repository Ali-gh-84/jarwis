"""Paired real-Ollama measurement: all 52 tools vs routed subset, alternating.

Both tool sets are measured in the same process, back to back, on the local
llama3.2 server, so CPU/thermal drift affects both equally. Output: JSON.
"""

from __future__ import annotations

import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ollama  # noqa: E402

from jarvis.config.settings import Settings  # noqa: E402
from jarvis.core.executor import Executor  # noqa: E402
from jarvis.core.router import classify_request, resolve_tool_schemas  # noqa: E402
from jarvis.tools.specs import SPECS  # noqa: E402

PROMPTS = [
    ("C_google_search", "Search Google for FastAPI tutorials."),
    (
        "E_messaging_draft",
        "Write this message to Saved Messages but do not send it: JARVIS performance test.",
    ),
]


def main() -> int:
    settings = Settings.load()
    executor = Executor(SPECS, settings=settings)
    all_schemas = executor.schemas()
    executor.close()
    by_name = {item["function"]["name"]: item for item in all_schemas}
    client = ollama.Client(timeout=settings.ollama_timeout_s)

    def call(tools, prompt):
        t0 = time.perf_counter()
        response = client.chat(
            model=settings.ollama_model,
            messages=[
                {"role": "system", "content": "You are JARVIS, a local Windows computer assistant."},
                {"role": "user", "content": prompt},
            ],
            tools=tools,
            options={"num_ctx": 8192, "temperature": 0.1, "num_predict": 128},
            keep_alive="5m",
        )
        return {
            "wall_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "prompt_eval_count": response.get("prompt_eval_count"),
            "eval_count": response.get("eval_count"),
            "prompt_eval_ms": round((response.get("prompt_eval_duration") or 0) / 1e6, 1),
            "load_ms": round((response.get("load_duration") or 0) / 1e6, 1),
            "tool_calls": [
                item["function"]["name"]
                for item in ((response.get("message") or {}).get("tool_calls") or [])
            ],
        }

    # Warm the model first.
    client.chat(
        model=settings.ollama_model,
        messages=[{"role": "user", "content": "hi"}],
        options={"num_ctx": 512, "num_predict": 1, "temperature": 0.0},
        keep_alive="5m",
    )

    out = {"model": settings.ollama_model, "pairs": 3, "results": {}}
    for name, prompt in PROMPTS:
        decision = classify_request(prompt)
        subset, _ = resolve_tool_schemas(decision, by_name)
        full_runs, subset_runs = [], []
        for _ in range(3):
            full_runs.append(call(all_schemas, prompt))
            subset_runs.append(call(subset, prompt))
        out["results"][name] = {
            "prompt": prompt,
            "full_tools": len(all_schemas),
            "subset_tools": len(subset),
            "full": full_runs,
            "subset": subset_runs,
            "full_median_wall_ms": round(statistics.median(r["wall_ms"] for r in full_runs), 1),
            "subset_median_wall_ms": round(statistics.median(r["wall_ms"] for r in subset_runs), 1),
            "full_prompt_tokens": [r["prompt_eval_count"] for r in full_runs],
            "subset_prompt_tokens": [r["prompt_eval_count"] for r in subset_runs],
            "full_prompt_ms": [r["prompt_eval_ms"] for r in full_runs],
            "subset_prompt_ms": [r["prompt_eval_ms"] for r in subset_runs],
        }
    text = json.dumps(out, indent=2)
    print(text)
    Path("benchmarks/results_ollama_paired.json").write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
