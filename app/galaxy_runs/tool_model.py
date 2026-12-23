"""Turn Galaxy's tool model (GET/POST /api/tools/{id}/build) into flat input descriptions.

Paths are Galaxy's run format: names in the input tree joined with '|', repeat blocks as
'name_0|...'. Nothing here knows about particular tools.
"""

import re
from typing import Any, Dict, Iterable, List, Optional

FILE_TYPES = {"data", "data_collection"}
# A rule learnt from one test, or naming one setting, is the likeliest mistake: it only warns.
ENFORCE_MIN_TESTS = 2
ENFORCE_MIN_SETTINGS = 2
SKIP_TYPES = {"hidden", "hidden_data", "baseurl", "upload_dataset"}
_REPEAT_INDEX = re.compile(r"_\d+\|")


def describe_inputs(model: Dict[str, Any], full: bool = False, keep: Iterable[str] = ()) -> Dict[str, Any]:
    """Flatten a tool model into {"inputs": [...], "all_count": n}.

    Trimmed (the default) keeps required inputs, every conditional's choice, file inputs, and the paths
    in keep. full=True keeps every setting, with the section it sits in, for the card's details panel.
    Inputs that apply in some branches of a conditional only carry "when".
    """
    everything = _walk(model.get("inputs", []), prefix="", section=None, when=None)
    all_count = sum(1 for e in everything if e["type"] != "repeat")
    if full:
        return {"inputs": everything, "all_count": all_count}
    kept = set(keep)
    return {"inputs": [e for e in everything if e["path"] in kept or _keep_trimmed(e)], "all_count": all_count}


# ------------------------------------------------------------------ "set at least one of" rules

def needs_one_of(model: Dict[str, Any], tests: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Groups of optional settings the tool's tests show it needs at least one of.

    A scope is the form's top level or one branch of a conditional; sections are layout and don't split
    it. Its candidates are the optional, non-file settings with an empty default (repeats left out).
    A rule is learnt when every test that reaches the scope (for a branch: chose it) sets a candidate;
    its settings are the candidates any of those tests set. Only the rule is learnt, never test values.
    A rule is enforced when ENFORCE_MIN_TESTS tests back it and it has ENFORCE_MIN_SETTINGS settings;
    otherwise it is only a warning.
    Returns [{"id", "needs_one_of": [paths], "label", "when"?: {selector path: value}, "tests", "enforced"}].
    """
    tested = [t.get("inputs") or {} for t in tests if isinstance(t, dict) and isinstance(t.get("inputs"), dict)]
    if not tested:
        return []
    entries = _walk(model.get("inputs", []), prefix="", section=None, when=None)
    repeats = [e["path"] for e in entries if e["type"] == "repeat"]
    defaults = {e["path"]: e.get("default") for e in entries if e.get("selector")}
    scopes: Dict[str, List[Dict[str, Any]]] = {}
    for e in entries:
        if (e.get("selector") or e["type"] == "repeat" or e["type"] in FILE_TYPES or not e.get("optional")
                or not _empty(e.get("default")) or _in_repeat(e["path"], repeats)):
            continue
        scopes.setdefault(repr(sorted((e.get("when") or {}).items())), []).append(e)
    rules = []
    for candidates in scopes.values():
        when = candidates[0].get("when") or {}
        applies = [t for t in tested
                   if all(_is_choice(_one(t.get(p, defaults.get(p))), v) for p, v in when.items())]
        if not applies or not all(any(set_value(t.get(c["path"])) for c in candidates) for t in applies):
            continue
        members = [c for c in candidates if any(set_value(t.get(c["path"])) for t in applies)]
        rule: Dict[str, Any] = {"id": members[0]["path"], "needs_one_of": [m["path"] for m in members],
                                "label": ", ".join(m["label"] for m in members)}
        if when:
            rule["when"] = dict(when)
        rule["tests"] = len(applies)
        rule["enforced"] = len(applies) >= ENFORCE_MIN_TESTS and len(members) >= ENFORCE_MIN_SETTINGS
        rules.append(rule)
    return rules


def rules_failed(model: Dict[str, Any], rules: List[Dict[str, Any]], inputs: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The rules whose branch the inputs choose and which they leave with no setting set.

    An input sent as null counts as left out: both fall back to Galaxy's default.
    """
    entries = {e["path"]: e for e in _walk(model.get("inputs", []), prefix="", section=None, when=None)}

    def given(path: str) -> Any:
        value = inputs.get(path)
        return (entries.get(path) or {}).get("default") if value is None else value

    return [rule for rule in rules
            if all(_is_choice(_one(given(p)), v) for p, v in (rule.get("when") or {}).items())
            and not any(set_value(given(p)) for p in rule["needs_one_of"])]


def rule_message(rule: Dict[str, Any]) -> str:
    return "Set at least one of: " + rule["label"]


def set_value(value: Any) -> bool:
    """Not null, "", an empty list or false. A list counts by its contents."""
    if isinstance(value, (list, tuple)):
        return any(set_value(v) for v in value)
    if value is None or value is False or value == {}:
        return False
    if isinstance(value, str):
        return value.strip() not in ("", "false", "False", "None")
    return True


def _one(value: Any) -> Any:
    return value[0] if isinstance(value, (list, tuple)) and len(value) == 1 else value


def _is_choice(value: Any, expected: Any) -> bool:
    expected_values = expected if isinstance(expected, list) else [expected]
    return str(value) in {str(v) for v in expected_values}


def _in_repeat(path: str, repeats: List[str]) -> bool:
    return any(re.match(re.escape(r) + r"_\d+\|", path) for r in repeats)


def input_types(model: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """path -> {"type", "multiple"} for every input, all branches included. Used to shape run requests.
    Repeat blocks are listed once, as block 0; look paths up with type_of()."""
    return {e["path"]: {"type": e["type"], "multiple": e.get("multiple", False)}
            for e in _walk(model.get("inputs", []), prefix="", section=None, when=None, templates=True)}


def type_of(types: Dict[str, Dict[str, Any]], path: str) -> Optional[Dict[str, Any]]:
    """Look up a path from input_types(), whichever repeat block it is in."""
    return types.get(path) or types.get(_REPEAT_INDEX.sub("_0|", path))


def _keep_trimmed(entry: Dict[str, Any]) -> bool:
    if entry["type"] in FILE_TYPES or entry["type"] == "repeat" or entry.get("selector"):
        return True
    return not entry.get("optional") and _empty(entry.get("default"))


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _walk(inputs: List[Dict[str, Any]], prefix: str, section: Optional[str], when: Optional[Dict[str, Any]],
          templates: bool = False) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for inp in inputs:
        kind = inp.get("type") or inp.get("model_class", "")
        name = inp.get("name", "")
        if kind == "conditional":
            out.extend(_conditional(inp, prefix, section, when, templates))
        elif kind == "section":
            out.extend(_walk(inp.get("inputs", []), f"{prefix}{name}|", inp.get("title") or inp.get("label") or name, when, templates))
        elif kind == "repeat":
            out.extend(_repeat(inp, prefix, section, when, templates))
        elif kind in SKIP_TYPES or inp.get("hidden"):
            continue
        else:
            out.append(_leaf(inp, prefix, section, when))
    return out


def _leaf(inp: Dict[str, Any], prefix: str, section: Optional[str], when: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    kind = inp.get("type", "")
    entry: Dict[str, Any] = {
        "path": f"{prefix}{inp.get('name', '')}",
        "label": inp.get("label") or inp.get("name", ""),
        "type": kind,
        "optional": bool(inp.get("optional", False)),
        "default": inp.get("value"),
    }
    if section:
        entry["section"] = section
    if inp.get("multiple"):
        entry["multiple"] = True
    if kind in ("select", "genomebuild", "data_column", "drill_down") and isinstance(inp.get("options"), list):
        entry["options"] = [o[1] for o in inp["options"] if isinstance(o, (list, tuple)) and len(o) > 1]
    if kind in FILE_TYPES:
        entry["formats"] = inp.get("extensions") or []
        if kind == "data_collection" and inp.get("collection_types"):
            entry["collection_types"] = inp["collection_types"]
        matches = _matches(inp.get("options"))
        if matches:
            entry["matches"] = matches
        entry.pop("default", None)
    if when:
        entry["when"] = dict(when)
    return entry


def _matches(options: Any) -> List[Dict[str, Any]]:
    """The thread history's datasets and collections Galaxy offers for a file input."""
    if not isinstance(options, dict):
        return []
    found = []
    for src in ("hda", "hdca"):
        for o in options.get(src) or []:
            found.append({"src": src, "id": o.get("id"), "name": o.get("name"), "hid": o.get("hid")})
    return found


def _conditional(inp: Dict[str, Any], prefix: str, section: Optional[str], when: Optional[Dict[str, Any]],
                 templates: bool) -> List[Dict[str, Any]]:
    name = inp.get("name", "")
    test = inp.get("test_param") or {}
    selector = _leaf(test, f"{prefix}{name}|", section, when)
    selector["selector"] = True
    selector_path = selector["path"]
    out = [selector]

    # Merge the branches: an input found in every case applies always, otherwise it gets "when".
    cases = inp.get("cases") or []
    by_path: Dict[str, Dict[str, Any]] = {}
    seen_in: Dict[str, List[Any]] = {}
    order: List[str] = []
    for case in cases:
        value = case.get("value")
        for e in _walk(case.get("inputs", []), f"{prefix}{name}|", section, when, templates):
            if e["path"] not in by_path:
                by_path[e["path"]] = e
                seen_in[e["path"]] = []
                order.append(e["path"])
            seen_in[e["path"]].append(value)
    for path in order:
        e = by_path[path]
        values = seen_in[path]
        if len(values) < len(cases):
            cond = dict(e.get("when") or {})
            cond[selector_path] = values[0] if len(values) == 1 else values
            e["when"] = cond
        out.append(e)
    return out


def _repeat(inp: Dict[str, Any], prefix: str, section: Optional[str], when: Optional[Dict[str, Any]],
            templates: bool) -> List[Dict[str, Any]]:
    name = inp.get("name", "")
    entry: Dict[str, Any] = {
        "path": f"{prefix}{name}",
        "label": inp.get("title") or name,
        "type": "repeat",
        "min": inp.get("min", 0),
        "max": inp.get("max"),
    }
    if section:
        entry["section"] = section
    if when:
        entry["when"] = dict(when)
    out = [entry]
    title = inp.get("title") or name
    blocks = [inp.get("inputs", [])] if templates else (inp.get("cache") or [])
    for i, block in enumerate(blocks):
        out.extend(_walk(block, f"{prefix}{name}_{i}|", f"{title} {i + 1}", when, templates))
    return out


def shape_inputs(inputs: Dict[str, Any], types: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Card inputs ({src, id} files) to the shape Galaxy's run and build requests take.

    A collection given to a single-file input runs the tool once per element (Galaxy's "batch").
    """
    shaped: Dict[str, Any] = {}
    for path, value in inputs.items():
        if _is_file(value):
            t = type_of(types, path) or {}
            if t.get("type") == "data" and value.get("src") == "hdca":
                shaped[path] = {"batch": True, "values": [value]}
            else:
                shaped[path] = {"values": [value]}
        elif isinstance(value, list) and value and all(_is_file(v) for v in value):
            shaped[path] = {"values": value}
        else:
            shaped[path] = value
    return shaped


def _is_file(value: Any) -> bool:
    return isinstance(value, dict) and value.get("src") in ("hda", "hdca") and bool(value.get("id"))
