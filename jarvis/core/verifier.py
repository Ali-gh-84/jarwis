"""Verification primitives.

The distinction that stops JARVIS from lying is encoded in :class:`Verification`:

* ``verifiable=False`` - there is no way to read back the effect (a key press, a
  mouse click, text sent to an application that exposes no readable buffer). The
  action may well have worked; JARVIS reports ``verified=False`` and says it could
  not confirm it. It never claims confirmation it does not have.
* ``verifiable=True, ok=False`` - reality was checked and it disagrees. The executor
  converts this into ``success=False`` regardless of what the handler returned.
* ``verifiable=True, ok=True`` - independently confirmed.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

import psutil

from jarvis.core import windows as win


@dataclass(frozen=True)
class Verification:
    ok: bool
    verifiable: bool = True
    detail: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "verifiable": self.verifiable,
            "detail": self.detail,
            "evidence": self.evidence,
        }


def confirmed(detail: str, **evidence: Any) -> Verification:
    return Verification(ok=True, verifiable=True, detail=detail, evidence=evidence)


def refuted(detail: str, **evidence: Any) -> Verification:
    return Verification(ok=False, verifiable=True, detail=detail, evidence=evidence)


def unverifiable(detail: str, **evidence: Any) -> Verification:
    return Verification(ok=False, verifiable=False, detail=detail, evidence=evidence)


def combine(*results: Verification) -> Verification:
    """Merge verifications: any refutation wins, otherwise the strongest result."""

    refutations = [item for item in results if item.verifiable and not item.ok]
    if refutations:
        return refuted("; ".join(item.detail for item in refutations),
                       **{k: v for item in refutations for k, v in item.evidence.items()})

    confirmed_items = [item for item in results if item.verifiable and item.ok]
    unverifiable_items = [item for item in results if not item.verifiable]

    if unverifiable_items:
        return unverifiable(
            "; ".join(item.detail for item in unverifiable_items),
            **{k: v for item in unverifiable_items for k, v in item.evidence.items()},
        )
    if confirmed_items:
        return confirmed(
            "; ".join(item.detail for item in confirmed_items),
            **{k: v for item in confirmed_items for k, v in item.evidence.items()},
        )
    return unverifiable("nothing to verify")


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------


def verify_window_open(app: str, *, windows: Iterable[win.WindowInfo] | None = None) -> Verification:
    found = win.find_windows(app, windows=windows)
    if found:
        return confirmed(
            f"{app} window present",
            window=found[0].describe(),
            window_count=len(found),
        )
    return refuted(f"no window found for {app}", app=app)


def verify_foreground(app: str) -> Verification:
    foreground = win.foreground_window()
    if foreground is None:
        return refuted("no foreground window could be read")
    if win.is_foreground(app, window=foreground):
        return confirmed(f"{app} is the foreground window", window=foreground.describe())
    return refuted(
        f"{app} is not the foreground window (foreground is "
        f"{foreground.title!r} / {foreground.exe})",
        foreground=foreground.describe(),
    )


def verify_process_running(exe_names: Iterable[str]) -> Verification:
    """True when at least one process with one of these exe names is running."""

    wanted = {name.lower() for name in exe_names if name}
    if not wanted:
        return unverifiable("no executable name to look for")

    matches: list[dict[str, Any]] = []
    for process in psutil.process_iter(["pid", "name"]):
        try:
            name = (process.info.get("name") or "").lower()
            if name in wanted:
                matches.append({"pid": process.info.get("pid"), "name": name})
        except Exception:
            continue

    if matches:
        return confirmed("process running", processes=matches[:5], count=len(matches))
    return refuted("process is not running", expected=sorted(wanted))


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


def verify_file(
    path: str | Path,
    *,
    min_bytes: int = 1,
    max_age_s: float = 30.0,
    check_dimensions: tuple[int, int] | None = None,
) -> Verification:
    target = Path(path)
    try:
        stat = target.stat()
    except FileNotFoundError:
        return refuted("file does not exist", path=str(target))
    except Exception as exc:
        return refuted(f"file could not be inspected: {exc}", path=str(target))

    if not target.is_file():
        return refuted("path is not a regular file", path=str(target))
    if stat.st_size < min_bytes:
        return refuted(
            f"file is empty ({stat.st_size} bytes)", path=str(target), size=stat.st_size
        )

    age = time.time() - stat.st_mtime
    if max_age_s is not None and age > max_age_s:
        return refuted(
            f"file was not written by this action (age {age:.1f}s)",
            path=str(target),
            age_s=round(age, 3),
        )

    evidence: dict[str, Any] = {
        "path": str(target),
        "size": stat.st_size,
        "age_s": round(age, 3),
    }

    if check_dimensions is not None:
        try:
            from PIL import Image

            with Image.open(target) as image:
                evidence["dimensions"] = list(image.size)
                if tuple(image.size) != tuple(check_dimensions):
                    return refuted(
                        f"image size {image.size} does not match expected "
                        f"{check_dimensions}",
                        **evidence,
                    )
        except Exception as exc:
            return refuted(f"image could not be read: {exc}", **evidence)

    return confirmed("file written", **evidence)
