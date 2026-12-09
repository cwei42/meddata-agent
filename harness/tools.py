"""Tool interface for the harness.

A toolset is a Python module (toolsets/<name>/__init__.py) that exposes

    def setup(params: dict) -> Toolset

The harness never imports anything domain-specific; it only sees Tool objects.
"""
import re
from dataclasses import dataclass, field
from typing import Callable, Optional

ENUM_MAX = 40           # more allowed values than this: checked, but not offered as a JSON schema enum


def _norm(v):
    return re.sub(r"\s+", " ", str(v).strip().lower())


@dataclass
class ToolResult:
    """What a tool returns: text for the model, optional images (data: URLs)."""
    text: str
    images: list = field(default_factory=list)


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict                      # JSON schema of the arguments
    fn: Callable[..., object]             # returns str or ToolResult
    read_only: bool = True
    # for write tools: args for which no confirmation is needed (e.g. a dry run)
    safe_when: Optional[Callable[[dict], bool]] = None
    # for write tools: extra text the user must see before approving (e.g. the code a skill will contain)
    preview: Optional[Callable[[dict], str]] = None
    # for write tools: args for which the call deletes or replaces existing data (always asked, see Policy)
    deletes: Optional[Callable[[dict], bool]] = None
    # allowed values per argument, read from the data when the model is asked: () -> {arg: [values]}.
    # Few values are offered as a JSON schema enum; every call is checked against them (see check()).
    choices: Optional[Callable[[], dict]] = None
    # arguments of choices that take several values, comma-separated (no enum for them: an enum allows one value)
    multi: tuple = ()

    def allowed_values(self):
        if not self.choices:
            return {}
        try:
            return {k: list(v or []) for k, v in (self.choices() or {}).items()}
        except Exception:
            return {}

    def check(self, args):
        """Arguments against the allowed values. Case and spaces do not matter (the value gets the allowed
        spelling); several values may be given comma-separated. Returns (args, None), or (args, message) when a
        value is not allowed: the tool is then not run, and the message lists the allowed values so the model can
        pick the one the user means. No synonyms or rules here - understanding the user is the model's job."""
        out = dict(args)
        for k, vals in self.allowed_values().items():
            v = out.get(k)
            if v in (None, "") or not isinstance(v, (str, int, float)):
                continue
            canon = {_norm(x): x for x in vals}
            parts = [p.strip() for p in str(v).split(",") if p.strip()] if k in self.multi else [str(v).strip()]
            bad = [p for p in parts if _norm(p) not in canon]
            if not bad:
                out[k] = ",".join(dict.fromkeys(canon[_norm(p)] for p in parts))
                continue
            if not vals:
                return args, f"NOT RUN: {k}='{v}' - there are no values for {k} in this data. Leave {k} out."
            listing = ", ".join(map(str, vals[:80])) + (f" ... ({len(vals)} in all)" if len(vals) > 80 else "")
            several = " (several: comma-separated)" if k in self.multi else " (one value)"
            return args, (f"NOT RUN: {k}='{bad[0]}' is not one of the values in this data. Values for {k}: "
                          f"{listing}. Call again with the value the user means{several}; if none fits, ask "
                          f"the user.")
        return out, None

    def needs_no_confirm(self, args):
        return bool(self.safe_when and self.safe_when(args))

    def needs_approval(self, args, confirm_writes=False):
        """True when the user must approve this call: deleting or replacing data always,
        other writes only with Policy.confirm_writes. Read-only tools and dry runs never."""
        if self.read_only or self.needs_no_confirm(args):
            return False
        return bool(confirm_writes or (self.deletes and self.deletes(args)))

    def schema(self):
        params = self.parameters
        allowed = self.allowed_values()
        if allowed:
            props = dict(params.get("properties", {}))
            for k, vals in allowed.items():
                if not (k in props and vals and len(vals) <= ENUM_MAX and props[k].get("type") == "string"):
                    continue
                if k in self.multi:
                    desc = props[k].get("description", "")
                    props[k] = {**props[k], "description": f"{desc} Values: {', '.join(map(str, vals))}".strip()}
                else:
                    props[k] = {**props[k], "enum": list(vals)}
            params = {**params, "properties": props}
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": params}}

    def call(self, args: dict) -> ToolResult:
        props = self.parameters.get("properties", {})
        clean = {k: v for k, v in args.items() if k in props and v not in (None, "")}
        out = self.fn(**clean)
        return out if isinstance(out, ToolResult) else ToolResult(str(out))


@dataclass
class Toolset:
    name: str
    tools: list
    redact: Optional[Callable[[str], str]] = None   # applied to tool output AND final answers
    describe: str = ""                              # one line shown at start (e.g. "33 patients, 54 series")
    # optional: turn plain reply text into a tool call, e.g. a ```python block -> ("run_python", {"code": ...})
    text_action: Optional[Callable[[str], Optional[tuple]]] = None
    # optional text added to the system prompt, e.g. the clinic's own vocabulary (configs/glossary.md)
    instructions: str = ""


def tool(name, description, parameters=None, read_only=True, safe_when=None, preview=None, deletes=None):
    """Decorator: turn a function into a Tool. Use inside setup() so it can close over state."""
    def wrap(fn):
        return Tool(name=name, description=description,
                    parameters=parameters or {"type": "object", "properties": {}},
                    fn=fn, read_only=read_only, safe_when=safe_when, preview=preview, deletes=deletes)
    return wrap


def describe_call(name, args, width=100):
    """Readable text of a tool call for approval prompts: short args inline, code/long text as a numbered block."""
    inline, blocks = [], []
    for k, v in (args or {}).items():
        if isinstance(v, str) and ("\n" in v or len(v) > width):
            lines = v.rstrip("\n").split("\n")
            blocks.append(f"--- {k} ({len(lines)} lines) ---\n" +
                          "\n".join(f"{i:3}  {line}" for i, line in enumerate(lines, 1)))
        else:
            inline.append(f"{k}={v!r}")
    return "\n".join([f"{name}({', '.join(inline)})"] + blocks)
