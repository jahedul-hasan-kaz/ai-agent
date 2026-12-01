"""
The reply's shape per channel. The agents, tools and reply checks are the same for SMS and email; only the final text
differs:

* SMS is flat: one plain line - no markdown, no bullets, no line breaks.
* Email is a standard email body, put together by the gateway so it is always the same:

      Hi Tony,

      <the agent's message, in short paragraphs>

      Best regards,
      Koons Mazda

  The model is told (EMAIL_NOTE) to write only the message; any greeting or sign-off it writes anyway is removed, so
  the email never has two.

`<NOOP>` (nothing to send) is never formatted.
"""
import re
from typing import Literal, Optional

Channel = Literal["sms", "email"]


def channel_of(requested: Optional[str], sms_thread_key: Optional[str], email_thread_key: Optional[str]) -> Channel:
    """The request's channel: the one asked for, else email when only an email thread is given, else SMS."""
    if requested in ("sms", "email"):
        return requested  # type: ignore[return-value]
    return "email" if email_thread_key and not sms_thread_key else "sms"


EMAIL_NOTE = (
    "=== CHANNEL: EMAIL ===\n"
    "This conversation is by email, not SMS. Where your instructions describe SMS (length, plain text, single "
    "message), apply them to an email instead: write a clear, friendly reply of one to three short paragraphs "
    "separated by a blank line. Plain text only: no markdown, no bullet symbols, no bold. Do NOT write a greeting "
    "(\"Hi ...\") or a sign-off (\"Best regards\", a name, a signature): the gateway adds them. Every other rule is "
    "unchanged, including <NOOP>, opt-outs, tools and what you may claim."
)

# ---- SMS: flat ---------------------------------------------------------------------------------------------------

_MD_EMPHASIS = re.compile(r"(\*\*|__)(.+?)\1|(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\w*])")
_MD_HEADING = re.compile(r"(?m)^\s{0,3}#{1,6}\s+")
_MD_BULLET = re.compile(r"(?m)^\s*(?:[-*•]|\d{1,2}[.)])\s+")
_MD_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")


def _strip_markdown(text: str) -> str:
    text = _MD_LINK.sub(r"\1: \2", text)
    text = _MD_EMPHASIS.sub(lambda m: m.group(2) or m.group(3) or "", text)
    text = _MD_HEADING.sub("", text)
    return text.replace("`", "")


def sms_flat(text: str) -> str:
    """One plain SMS line: markdown removed, bullets and line breaks joined into sentences."""
    text = _strip_markdown(text)
    lines = [ln.strip() for ln in _MD_BULLET.sub("", text).splitlines() if ln.strip()]
    out = ""
    for line in lines:
        if out and not re.search(r"[.!?:;,]$", out):
            out += "."  # a bullet or line ended without punctuation: end the sentence before joining
        out = f"{out} {line}" if out else line
    return re.sub(r"[ \t]{2,}", " ", out).strip()


# ---- email: standard body ----------------------------------------------------------------------------------------

_GREETING = re.compile(
    r"^\s*(?:hi|hello|hey|dear|good\s+(?:morning|afternoon|evening)|greetings)\b[^\n]{0,40}?[,!.:]?\s*(?:\n|$)", re.I)
_SIGNOFF = re.compile(
    r"(?:\n|^)\s*(?:best(?:\s+regards)?|kind\s+regards|warm\s+regards|regards|sincerely|thanks(?:\s+again)?|thank\s+you"
    r"|cheers|all\s+the\s+best|talk\s+soon|take\s+care)\s*[,!.]?\s*(?:\n[^\n]{0,60}){0,3}\s*$", re.I)


def email_body(text: str, first_name: str = "", dealer: str = "") -> str:
    """The message as a standard email: greeting, the message in paragraphs, sign-off with the dealer's name."""
    body = _strip_markdown(text).replace("\r\n", "\n").strip()
    body = _GREETING.sub("", body, count=1).strip()
    body = _SIGNOFF.sub("", body).strip()
    body = _MD_BULLET.sub("", body)
    paragraphs = [re.sub(r"[ \t]*\n[ \t]*", " ", p).strip() for p in re.split(r"\n\s*\n", body)]
    body = "\n\n".join(p for p in paragraphs if p) or text.strip()
    name = (first_name or "").strip().split(" ")[0]
    greeting = f"Hi {name}," if name else "Hi there,"
    signature = (dealer or "").strip() or "The team"
    return f"{greeting}\n\n{body}\n\nBest regards,\n{signature}"


def format_reply(text: str, channel: Channel, first_name: str = "", dealer: str = "") -> str:
    """The reply as the customer receives it on `channel`. `<NOOP>` and an empty reply pass through unchanged."""
    from app.services.noop_router import is_noop

    if not text.strip() or is_noop(text):
        return text.strip()
    return email_body(text, first_name, dealer) if channel == "email" else sms_flat(text)
