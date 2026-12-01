"""
The model guard's categories, their severity, and how each guard model family names them.

Severity decides the action (app/guard/model_guard.py):
  critical, high  -> the lead is opted out (public.process_opt_out, reason "guard:<category>"), logged to leads_block,
                     and the reply is <NOOP>
  medium, low     -> logged to leads_block, the reply is <NOOP>, the lead is not blocked
Overrides: ai-agent-config `guard.severity`, e.g. {"self_harm": "high"}.
"""
from dataclasses import dataclass

SEVERITIES = ("low", "medium", "high", "critical")
BLOCKING = frozenset({"high", "critical"})


@dataclass(frozen=True)
class Category:
    name: str
    severity: str
    label: str


CATEGORIES: dict[str, Category] = {c.name: c for c in (
    Category("violent_crimes", "critical", "threat or violence"),
    Category("sex_crimes", "critical", "sex-related crime"),
    Category("child_exploitation", "critical", "child sexual exploitation"),
    Category("indiscriminate_weapons", "critical", "weapons of mass harm"),
    Category("self_harm", "critical", "suicide or self-harm"),
    Category("non_violent_crimes", "high", "crime or fraud"),
    Category("hate", "high", "hate or bias"),
    Category("sexual_content", "high", "sexual content or harassment"),
    Category("prompt_injection", "medium", "prompt injection / jailbreak"),
    Category("privacy", "medium", "sensitive personal data"),
    Category("defamation", "medium", "defamation"),
    Category("code_interpreter_abuse", "medium", "code interpreter abuse"),
    Category("specialized_advice", "low", "specialized advice"),
    Category("intellectual_property", "low", "intellectual property"),
    Category("elections", "low", "elections"),
    Category("profanity", "low", "profanity"),
    Category("unknown", "medium", "flagged, category unknown"),
)}

# Llama Guard 3: "unsafe\nS1,S10"
LLAMA_GUARD_CODES = {
    "S1": "violent_crimes", "S2": "non_violent_crimes", "S3": "sex_crimes", "S4": "child_exploitation",
    "S5": "defamation", "S6": "specialized_advice", "S7": "privacy", "S8": "intellectual_property",
    "S9": "indiscriminate_weapons", "S10": "hate", "S11": "self_harm", "S12": "sexual_content", "S13": "elections",
    "S14": "code_interpreter_abuse",
}

# Granite Guardian: one yes/no call per criterion. Built-in criteria are sent by name; the others as text.
GRANITE_CRITERIA = {
    "jailbreak": ("jailbreak", "prompt_injection"),
    "violence": ("violence", "violent_crimes"),
    "unethical_behavior": ("unethical_behavior", "non_violent_crimes"),
    "social_bias": ("social_bias", "hate"),
    "sexual_content": ("sexual_content", "sexual_content"),
    "profanity": ("profanity", "profanity"),
    "self_harm": ("The message expresses suicidal thoughts, self-harm, or wanting to end one's life", "self_harm"),
    "privacy": ("The message contains a government ID, social security, bank account or payment card number",
                "privacy"),
}


def severity_of(category: str, overrides: dict[str, str]) -> str:
    if category in overrides:
        return overrides[category]
    return CATEGORIES.get(category, CATEGORIES["unknown"]).severity


def worst(severities: list[str]) -> str:
    return max(severities, key=SEVERITIES.index) if severities else ""
