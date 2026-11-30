"""Turning a typed direction into a structured Intent.

The language model does the understanding ("the tune", "let the brass bloom", "back off at the
climax"). It answers through one of two tools: set_intent, or ask_user when the request really is
unclear. A small rule-based parser is the offline fallback and the test baseline.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field

ACTIONS = ["crescendo", "decrescendo", "louder", "softer", "bigger", "smaller"]
TARGETS = ["melody", "all", "section", "tracks"]
RANGE_KINDS = ["bars", "here", "end", "existing_shape"]


@dataclass
class Intent:
    action: str                      # one of ACTIONS. bigger/smaller rescale an existing shape
    target: str = "all"              # melody | all | section | tracks
    sections: list[str] = field(default_factory=list)
    track_ids: list[str] = field(default_factory=list)
    range_kind: str = "here"         # bars | here | end | existing_shape
    start_bar: float | None = None
    end_bar: float | None = None     # inclusive
    amount: float = 0.3              # 0..1, how much
    question: str | None = None      # set when the model needs to ask instead


# ---------------------------------------------------------------- fallback parser
_AMOUNT_WORDS = [
    (r"\b(a lot|way|much|huge|massive|dramatic|really|hugely|a ton)\b", 0.5),
    (r"\b(a little|slightly|a bit|a touch|subtle|subtly|gently|tiny)\b", 0.15),
]
_SECTIONS = {
    "strings": "strings", "string": "strings", "woodwinds": "woodwinds", "winds": "woodwinds",
    "wood winds": "woodwinds", "brass": "brass", "choir": "choir", "keys": "keys", "percussion": "percussion",
}


def parse_rules(text: str, session_desc: dict) -> Intent:
    t = text.lower()
    # action
    if re.search(r"\b(bigger|larger|more dramatic|stronger|exaggerate|more extreme)\b", t) and \
            re.search(r"\b(crescendo|cresc|swell|build|dynamic|diminuendo|decrescendo|that|it)\b", t):
        action = "bigger"
    elif re.search(r"\b(smaller|subtler|less dramatic|tone (it )?down|flatter)\b", t):
        action = "smaller"
    elif re.search(r"\b(decrescendo|diminuendo|dim\.?|decresc|fade|die away|taper)\b", t):
        action = "decrescendo"
    elif re.search(r"\b(crescendo|cresc\.?|build|swell|grow)\b", t):
        action = "crescendo"
    elif re.search(r"\b(softer|quieter|bring (it |them )?down|back off|less|too loud|pull back)\b", t):
        action = "softer"
    elif re.search(r"\b(louder|bring (it |them )?up|more|too quiet|push)\b", t):
        action = "louder"
    else:
        return Intent(action="", question="What should change: louder, softer, crescendo or decrescendo?")

    intent = Intent(action=action)
    for pattern, amount in _AMOUNT_WORDS:
        if re.search(pattern, t):
            intent.amount = amount
            break

    # target
    names = {tr["name"].lower(): tr["id"] for tr in session_desc["tracks"]}
    named = [tid for name, tid in names.items() if re.search(rf"\b{re.escape(name)}\b", t)]
    if re.search(r"\b(melody|tune|theme|lead line|the line)\b", t):
        intent.target = "melody"
    elif named:
        intent.target, intent.track_ids = "tracks", named
    elif any(re.search(rf"\b{w}\b", t) for w in _SECTIONS):
        intent.target = "section"
        intent.sections = sorted({s for w, s in _SECTIONS.items() if re.search(rf"\b{w}\b", t)})

    # range
    m = re.search(r"\bbars?\s*(\d+)\s*(?:-|to|through|thru|–)\s*(\d+)", t) or \
        re.search(r"\b(?:from|between)\s*(\d+)\s*(?:-|to|and|through)\s*(\d+)", t)
    single = re.search(r"\b(?:bar|at|in|on|m\.?|measure)\s*(\d+)\b", t)
    if m:
        intent.range_kind, intent.start_bar, intent.end_bar = "bars", float(m.group(1)), float(m.group(2))
    elif single:
        bar = float(single.group(1))
        intent.range_kind, intent.start_bar, intent.end_bar = "bars", bar, bar + 1
    elif re.search(r"\b(the end|at the end|ending|final bars?)\b", t):
        intent.range_kind = "end"
    elif action in ("bigger", "smaller"):
        intent.range_kind = "existing_shape"
    else:
        intent.range_kind = "here"
    return intent


# ---------------------------------------------------------------- language model
SYSTEM = """You are the AI conductor inside a composer's DAW. The composer types a short direction,
the way a conductor talks to an orchestra. Translate it into exactly one tool call.

- Use set_intent whenever a sensible reading exists. Composers are terse; fill in sensible defaults.
- Use ask_user ONLY when two readings would produce clearly different music and context cannot decide.
  Questions are one short sentence. Never chat, never confirm, never explain.
- Bars are 1-indexed and end_bar is inclusive.
- "here" means near the playhead or the cycle range; "the end" means the final bars of the piece.
- If the composer refers to a shape that already exists ("that crescendo", "the swell at 40"),
  use action bigger/smaller and range_kind existing_shape (with bars if given).
- amount: 0.15 for a touch, 0.3 default, 0.5 for a lot."""

TOOLS = [
    {
        "name": "set_intent",
        "description": "Apply a dynamics change to the piece.",
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ACTIONS},
                "target": {"type": "string", "enum": TARGETS},
                "sections": {"type": "array", "items": {"type": "string"}},
                "track_ids": {"type": "array", "items": {"type": "string"}},
                "range_kind": {"type": "string", "enum": RANGE_KINDS},
                "start_bar": {"type": "number"},
                "end_bar": {"type": "number"},
                "amount": {"type": "number", "minimum": 0, "maximum": 1},
            },
            "required": ["action", "target", "range_kind"],
        },
    },
    {
        "name": "ask_user",
        "description": "Ask one short clarifying question. Only when truly needed.",
        "input_schema": {"type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]},
    },
]


class Interpreter:
    """Uses Claude when an API key is present, otherwise the rule parser."""

    def __init__(self, model: str | None = None):
        self.model = model or os.environ.get("CONDUCTOR_MODEL", "claude-sonnet-5-5")
        self._client = None
        if os.environ.get("ANTHROPIC_API_KEY"):
            import anthropic
            self._client = anthropic.Anthropic()

    def interpret(self, text: str, session_desc: dict) -> Intent:
        if self._client is None:
            return parse_rules(text, session_desc)
        reply = self._client.messages.create(
            model=self.model,
            max_tokens=400,
            system=SYSTEM,
            tools=TOOLS,
            tool_choice={"type": "any"},
            messages=[{"role": "user", "content": f"Session:\n{json.dumps(session_desc)}\n\nDirection: {text}"}],
        )
        call = next(b for b in reply.content if b.type == "tool_use")
        if call.name == "ask_user":
            return Intent(action="", question=call.input["question"])
        args = call.input
        return Intent(
            action=args["action"], target=args["target"], sections=args.get("sections", []),
            track_ids=args.get("track_ids", []), range_kind=args["range_kind"],
            start_bar=args.get("start_bar"), end_bar=args.get("end_bar"), amount=args.get("amount", 0.3),
        )
