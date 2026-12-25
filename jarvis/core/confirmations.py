"""Central pending-action confirmation store.

Sensitive actions (sending a message, force-killing a process, closing an
application) are prepared and stored here instead of being executed immediately.
Only an explicit ``/confirm ACTION_ID`` command from the same authorized Telegram
chat can execute them.

Guarantees enforced by this module, not by the language model:

* confirmation is bound to the chat id that created the action,
* every action has a unique id and can be used only once,
* actions expire after a configurable timeout,
* confirming with different arguments (changed recipient or message) is refused,
* creating a new pending action for the same chat and tool invalidates earlier
  pending actions of that tool, so an old prompt can never send stale content,
* duplicate confirmation is refused because the action is marked used before it
  is returned.

The store keeps a small confirmed ledger so the executor can verify that the
confirmation it is handed really came from this store for this tool and these
exact arguments.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping


def arguments_digest(tool_name: str, arguments: Mapping[str, Any]) -> str:
    """Stable digest of a tool name and its exact arguments."""

    payload = json.dumps(
        {"tool": tool_name, "args": dict(arguments)},
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8", "surrogatepass")).hexdigest()


@dataclass
class PendingAction:
    action_id: str
    chat_id: int
    tool_name: str
    arguments: dict[str, Any]
    preview: str
    risk: str
    created_at: float
    expires_at: float
    used: bool = False
    cancelled: bool = False
    _clock: Callable[[], float] = field(default=time.time, repr=False, compare=False)

    @property
    def digest(self) -> str:
        return arguments_digest(self.tool_name, self.arguments)

    def is_expired(self, now: float | None = None) -> bool:
        moment = self._clock() if now is None else now
        return moment >= self.expires_at

    @property
    def status(self) -> str:
        if self.used:
            return "used"
        if self.cancelled:
            return "cancelled"
        if self.is_expired():
            return "expired"
        return "pending"

    def public_dict(self) -> dict[str, Any]:
        """Safe data for the tool result / confirmation prompt (no internals)."""

        return {
            "action_id": self.action_id,
            "tool": self.tool_name,
            "risk": self.risk,
            "preview": self.preview,
            "expires_in_s": max(0, int(round(self.expires_at - self._clock()))),
            "status": self.status,
            "confirm_command": f"/confirm {self.action_id}",
            "cancel_command": f"/cancel {self.action_id}",
        }


@dataclass(frozen=True)
class ConfirmationOutcome:
    action: PendingAction | None = None
    error_code: str | None = None
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.action is not None and self.error_code is None


@dataclass(frozen=True)
class _LedgerEntry:
    chat_id: int
    tool_name: str
    digest: str
    consumed_at: float


class ConfirmationStore:
    """Thread-safe store of pending confirmations."""

    def __init__(
        self,
        *,
        ttl_s: float = 120.0,
        max_pending: int = 200,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.ttl_s = max(1.0, float(ttl_s))
        self.max_pending = max(10, int(max_pending))
        self._clock = clock
        self._lock = threading.Lock()
        self._pending: dict[str, PendingAction] = {}
        self._ledger: dict[str, _LedgerEntry] = {}
        self._order: list[str] = []

    # ------------------------------------------------------------------
    def create(
        self,
        *,
        chat_id: int,
        tool_name: str,
        arguments: Mapping[str, Any],
        preview: str,
        risk: str = "high",
        ttl_s: float | None = None,
    ) -> PendingAction:
        now = self._clock()
        lifetime = self.ttl_s if ttl_s is None else max(1.0, float(ttl_s))

        with self._lock:
            self._prune_locked(now)

            # A new request for the same tool in the same chat supersedes older
            # pending requests: changed recipient or message invalidates the old
            # confirmation.
            for existing in self._pending.values():
                if (
                    existing.chat_id == chat_id
                    and existing.tool_name == tool_name
                    and existing.status == "pending"
                ):
                    existing.cancelled = True

            action = PendingAction(
                action_id=uuid.uuid4().hex[:10],
                chat_id=chat_id,
                tool_name=tool_name,
                arguments=json.loads(json.dumps(dict(arguments), ensure_ascii=False, default=str)),
                preview=preview,
                risk=risk,
                created_at=now,
                expires_at=now + lifetime,
                _clock=self._clock,
            )
            self._pending[action.action_id] = action
            self._order.append(action.action_id)
            return action

    # ------------------------------------------------------------------
    def get(self, action_id: str) -> PendingAction | None:
        with self._lock:
            return self._pending.get(action_id)

    def cancel(self, action_id: str, chat_id: int) -> ConfirmationOutcome:
        with self._lock:
            action = self._pending.get(action_id)
            if action is None:
                return ConfirmationOutcome(error_code="confirmation_not_found",
                                           message="این شناسهٔ تأیید وجود ندارد.")
            if action.chat_id != chat_id:
                return ConfirmationOutcome(error_code="unauthorized_confirmation",
                                           message="این تأیید متعلق به این چت نیست.")
            if action.used:
                return ConfirmationOutcome(error_code="already_used",
                                           message="این تأیید قبلاً استفاده شده است.")
            if action.cancelled:
                return ConfirmationOutcome(error_code="already_cancelled",
                                           message="این تأیید قبلاً لغو شده است.")
            action.cancelled = True
            return ConfirmationOutcome(action=action, message="درخواست لغو شد.")

    def consume(
        self,
        action_id: str,
        chat_id: int,
        *,
        tool_name: str | None = None,
        arguments: Mapping[str, Any] | None = None,
    ) -> ConfirmationOutcome:
        """Validate and mark a pending action as used (single use)."""

        with self._lock:
            action = self._pending.get(action_id)
            if action is None:
                return ConfirmationOutcome(
                    error_code="confirmation_not_found",
                    message="این شناسهٔ تأیید وجود ندارد یا منقضی شده است.",
                )
            if action.chat_id != chat_id:
                return ConfirmationOutcome(
                    error_code="unauthorized_confirmation",
                    message="این تأیید متعلق به این چت نیست.",
                )
            if action.used:
                return ConfirmationOutcome(
                    error_code="already_used",
                    message="این تأیید قبلاً استفاده شده است و دوباره اجرا نمی‌شود.",
                )
            if action.cancelled:
                return ConfirmationOutcome(
                    error_code="already_cancelled",
                    message="این تأیید لغو شده است.",
                )
            if action.is_expired():
                return ConfirmationOutcome(
                    error_code="confirmation_expired",
                    message="مهلت این تأیید تمام شده است. لطفاً درخواست را دوباره بفرستید.",
                )
            if tool_name is not None and action.tool_name != tool_name:
                return ConfirmationOutcome(
                    error_code="confirmation_mismatch",
                    message="این تأیید برای این عملیات صادر نشده است.",
                )
            if arguments is not None and action.digest != arguments_digest(action.tool_name, arguments):
                return ConfirmationOutcome(
                    error_code="confirmation_mismatch",
                    message="مقصد یا متن پیام تغییر کرده است؛ تأیید قبلی معتبر نیست.",
                )

            # Single use: mark before handing it out.
            action.used = True
            self._ledger[action.action_id] = _LedgerEntry(
                chat_id=action.chat_id,
                tool_name=action.tool_name,
                digest=action.digest,
                consumed_at=self._clock(),
            )
            return ConfirmationOutcome(action=action, message="تأیید شد.")

    def _ledger_matches_locked(
        self,
        action_id: str | None,
        chat_id: int | None,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> bool:
        if not action_id or chat_id is None:
            return False
        entry = self._ledger.get(action_id)
        if entry is None:
            return False
        return (
            entry.chat_id == chat_id
            and entry.tool_name == tool_name
            and entry.digest == arguments_digest(tool_name, arguments)
        )

    def is_confirmed(
        self,
        action_id: str | None,
        *,
        chat_id: int | None,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> bool:
        """True only for an action consumed from this store for this exact call."""

        with self._lock:
            return self._ledger_matches_locked(action_id, chat_id, tool_name, arguments)

    def authorize(
        self,
        action_id: str | None,
        *,
        chat_id: int | None,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> bool:
        """Check a consumed confirmation and spend it for execution (once only)."""

        with self._lock:
            if not self._ledger_matches_locked(action_id, chat_id, tool_name, arguments):
                return False
            self._ledger.pop(str(action_id), None)
            return True

    # ------------------------------------------------------------------
    def _prune_locked(self, now: float) -> None:
        stale = [
            action_id
            for action_id, action in self._pending.items()
            if action.status != "pending" and (now - action.created_at) > max(self.ttl_s * 4, 600)
        ]
        for action_id in stale:
            self._pending.pop(action_id, None)
            if action_id in self._order:
                self._order.remove(action_id)

        while len(self._pending) > self.max_pending and self._order:
            oldest = self._order.pop(0)
            self._pending.pop(oldest, None)

        if len(self._ledger) > 1000:
            # Keep the ledger bounded; old ids are far beyond their TTL.
            for action_id in list(self._ledger)[: len(self._ledger) - 500]:
                self._ledger.pop(action_id, None)
