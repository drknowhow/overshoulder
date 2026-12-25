"""Gateway refusals. Each carries a stable `code` that MCP/CLI callers can branch on."""

from __future__ import annotations


class GatewayError(RuntimeError):
    code = "gateway_error"

    def to_dict(self) -> dict:
        return {"code": self.code, "message": str(self)}


class Unauthorized(GatewayError):
    code = "unauthorized"


class NotGranted(GatewayError):
    """The client is known but may not take this kind of scope."""
    code = "not_granted"


class LeaseBusy(GatewayError):
    code = "lease_busy"

    def __init__(self, message: str, holder: str, position: int | None = None):
        super().__init__(message)
        self.holder = holder
        self.position = position

    def to_dict(self) -> dict:
        return {**super().to_dict(), "holder": self.holder, "position": self.position}


class LeaseInvalid(GatewayError):
    """No lease, an expired lease, or a lease held by someone else."""
    code = "lease_invalid"


class LeaseRevoked(GatewayError):
    """The watchdog (panic key, human input) or an operator revoked the lease."""
    code = "lease_revoked"


class Paused(GatewayError):
    code = "paused"


class TakenOver(GatewayError):
    """The person has this window for themselves until they hand it back."""
    code = "taken_over"

    def __init__(self, sent: bool = False):
        """sent: whether the step that this refuses was sent before that."""
        super().__init__("the person has taken over this window. No agent can use it or see it until they hand it "
                         "back. Do something else meanwhile, or ask them; then look at the window afresh"
                         + (". Your last step was sent just before that and may have worked" if sent else ""))


class NotYourTurn(GatewayError):
    """Several agents share a window, and only one of them acts."""
    code = "not_your_turn"

    def __init__(self, message: str = "you only watch this window. To act in it, call take_scope for it without watch: "
                                      "you get the turn when the agent that has it hands over or is done. Then look "
                                      "at the window afresh"):
        super().__init__(message)


class MarkRefused(GatewayError):
    """A mark can't be shown there: no room for it, too close to a button that decides something, or too many."""
    code = "mark_refused"


class Denied(GatewayError):
    """A hard deny: secure desktop, elevated window, password field. No grant unlocks these."""
    code = "denied"


class Narrowed(GatewayError):
    """A limit on this session refused the action: read_only, no_typing or deny_processes. set_by says
    whether the caller asked for it in take_scope ("session") or the person set it ("person")."""
    code = "narrowed"

    def __init__(self, message: str, limit: str, set_by: str):
        super().__init__(message)
        self.limit = limit
        self.set_by = set_by

    def to_dict(self) -> dict:
        return {**super().to_dict(), "limit": self.limit, "set_by": self.set_by}


class ApprovalRequired(GatewayError):
    """The action turned out to need the person's Yes when it was too late to ask for it. Nothing was sent."""
    code = "approval_required"


class ApprovalDenied(GatewayError):
    """The person said No (answered_by names where), or nobody answered in time (answered_by None)."""
    code = "approval_denied"

    def __init__(self, message: str, answered_by: str | None = None):
        super().__init__(message)
        self.answered_by = answered_by

    def to_dict(self) -> dict:
        return {**super().to_dict(), "answered_by": self.answered_by}


class TargetStale(GatewayError):
    """The bound target moved, changed or vanished between observe and act."""
    code = "target_stale"


class TargetChanged(GatewayError):
    """What the person approved is no longer what the action would do: the target, the text at a point
    or the focused control changed while they decided, or the approval is too old."""
    code = "target_changed"


class VerifyFailed(GatewayError):
    code = "verify_failed"


class NoAnswer(GatewayError):
    """The action was sent to the app once, and nothing says whether it took effect. No other method follows it,
    and whoever asked has to look before asking again."""
    code = "no_answer"


class AppBusy(GatewayError):
    """The app is not answering, so nothing was sent to it."""
    code = "app_busy"

    def __init__(self, why: str, then: str = "Wait, then look again"):
        super().__init__(f"the app is busy: {why}, so nothing was sent to it. {then}")


class Unavailable(GatewayError):
    """A person could not use the control now either: it is disabled, a dialog has to be answered first, or another
    control keeps the focus. So the action did nothing to it, and no other method may get past that."""
    code = "unavailable"


class NeedsRealInput(GatewayError):
    """No background method reaches this, and the input mode or the method forbids the person's mouse
    and keyboard."""
    code = "needs_real_input"


class PatternUnsupported(GatewayError):
    """The control offers none of the UI Automation patterns this action can use (its attempts say
    which were tried). The message says which action to use instead."""
    code = "pattern_unsupported"


class TypingMismatch(GatewayError):
    """Typing reached the field, but it does not read back as the typed text (characters lost or out of
    order). Nothing is retyped, because part of it arrived."""
    code = "typing_mismatch"


class PersonActive(GatewayError):
    """The person comes first: they used the mouse or keyboard too recently to borrow them, or they are in the
    agent's own window."""
    code = "person_active"


class NotThere(GatewayError):
    """A control or a window that a step waits for did not come in time, or more than one is meant."""
    code = "not_there"


class OtherDesktop(GatewayError):
    """The window is on a desktop that is not in view, and work in it would switch the person's screen there."""
    code = "other_desktop"

    def __init__(self, why: str):
        super().__init__(f"this window is on another desktop, and {why}. Ask the person to move it to the desktop they "
                         "are on (in Task View), and go on then")


class WindowOpened(GatewayError):
    """A window opened that the agent has not announced, before a step was sent."""
    code = "window_opened"

    def __init__(self, titles: list[str]):
        """titles: for the agent. They are not in the message, which goes to the log."""
        super().__init__("a window opened that you have not announced, so nothing was sent. Look first")
        self.titles = titles


class SwitchedOff(GatewayError):
    """The person has switched this part of Overshoulder off."""
    code = "switched_off"


class LookFirst(GatewayError):
    """The person has used the window since the agent last looked at it. Nothing was sent."""
    code = "look_first"
