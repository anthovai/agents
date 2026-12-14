"""Reports from learning statistics the LMS has already computed — contract 2.0.

The LMS sends what it counted: enrolments, completions, overdue courses,
monthly series, skill-gap results, each with an id, a unit and a definition.
The model writes the report. It never touches a database and never counts
anything itself.

The rule that matters is the one the LMS team stated: no number, score or
number of hours the LMS did not supply. It is enforced on the text, not
requested of the model:

  - every figure in the report must equal a value that was sent, or one this
    file computed from values that were sent (a ratio the LMS asked for, the
    change across a series, the size of a skill gap). Anything else and the
    report is sent back once, then refused;
  - which data a figure came from is worked out here, by matching it against
    the values, and returned beside it. The model is not asked, so it cannot
    attach a figure to the wrong metric;
  - every section names the data it rests on, by id, and the ids are checked.

The other rule — a learning score is not a level of expertise — is in the
prompt, and in the shape of the data: levels arrive only as skill-gap
results, and the material says so beside them.
"""
from __future__ import annotations

import datetime
import json
import re
import secrets
from typing import Any

from . import guard
from .contract import ContractError
from .lesson import CONTRACT, TooLarge, _ref, parse  # noqa: F401  (CONTRACT re-exported)

TASKS = {"report", "answer", "watchlist", "recommendations"}

MAX_METRICS = 100
MAX_SERIES = 20
MAX_POINTS = 60
MAX_SKILLS = 100
MAX_RATIOS = 30
MAX_REFERENCES = 10
MAX_REFERENCE_TEXT = 5_000
MAX_DEFINITION = 500
MAX_LABEL = 200
MAX_SECTIONS = 12

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")
_THAI = re.compile(r"[฀-๿]")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
# 1,200 and 12,000,000 — written by people and by models; not decimals.
_GROUPED = re.compile(r"\b\d{1,3}(?:,\d{3})+\b")
_THAI_DIGITS = str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789")


# --------------------------------------------------------------------------
# What may be sent
# --------------------------------------------------------------------------

def _text(value: Any, path: str, limit: int, required: bool = True) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str) or (required and not value.strip()):
        raise ContractError(path, "must be a non-empty string" if required else "must be a string")
    if len(value) > limit:
        raise TooLarge(path, f"longer than {limit} characters")
    return value.strip()


def _number(value: Any, path: str) -> float | int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ContractError(path, "must be a number")
    if value != value or value in (float("inf"), float("-inf")):
        raise ContractError(path, "must be a finite number")
    return value


def _ident(value: Any, path: str, seen: set[str]) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ContractError(path, "must be 1-64 letters, digits or . _ : -")
    if value in seen:
        raise ContractError(path, "is used twice; ids must be unique across the request")
    seen.add(value)
    return value


def _date(value: Any, path: str) -> datetime.date:
    if not isinstance(value, str):
        raise ContractError(path, "must be a date, YYYY-MM-DD")
    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        raise ContractError(path, "must be a date, YYYY-MM-DD")


def _list(value: Any, path: str, limit: int, required: bool = False) -> list:
    if value is None and not required:
        return []
    if not isinstance(value, list) or (required and not value):
        raise ContractError(path, "must be a non-empty list" if required else "must be a list")
    if len(value) > limit:
        raise TooLarge(path, f"more than {limit} entries")
    return value


def _fields(item: Any, path: str, allowed: set[str]) -> dict:
    if not isinstance(item, dict):
        raise ContractError(path, "must be an object")
    unknown = sorted(set(item) - allowed)
    if unknown:
        # A top-level field is named on its own, as in /v2/lesson/tasks.
        where = unknown[0] if path == "body" else f"{path}.{unknown[0]}"
        raise ContractError(where, "is not part of the contract")
    return item


def request(payload: Any) -> dict[str, Any]:
    """Validate a report request, returning exactly what will be used."""
    body = _fields(payload, "body", {"task", "language", "question", "user_ref", "scope",
                                     "period", "metrics", "ratios", "series", "skill_gaps",
                                     "references"})
    task = body.get("task")
    if task not in TASKS:
        raise ContractError("task", f"must be one of {', '.join(sorted(TASKS))}")
    language = body.get("language", "auto")
    if language not in ("th", "en", "auto"):
        raise ContractError("language", "must be th, en or auto")
    question = _text(body.get("question"), "question", 1000, required=(task == "answer"))

    scope = _fields(body.get("scope") or {}, "scope", {"label", "ref"})
    period = _fields(body.get("period"), "period", {"from", "to", "label"})
    start, end = _date(period.get("from"), "period.from"), _date(period.get("to"), "period.to")
    if end < start:
        raise ContractError("period.to", "is before period.from")

    seen: set[str] = set()
    metrics = []
    for n, item in enumerate(_list(body.get("metrics"), "metrics", MAX_METRICS)):
        where = f"metrics[{n}]"
        item = _fields(item, where, {"metric_id", "label", "value", "unit", "definition"})
        metrics.append({
            "metric_id": _ident(item.get("metric_id"), f"{where}.metric_id", seen),
            "label": _text(item.get("label"), f"{where}.label", MAX_LABEL),
            "value": _number(item.get("value"), f"{where}.value"),
            "unit": _text(item.get("unit"), f"{where}.unit", 50),
            "definition": _text(item.get("definition"), f"{where}.definition", MAX_DEFINITION),
        })
    by_metric = {m["metric_id"]: m for m in metrics}

    ratios = []
    for n, item in enumerate(_list(body.get("ratios"), "ratios", MAX_RATIOS)):
        where = f"ratios[{n}]"
        item = _fields(item, where, {"ratio_id", "label", "numerator", "denominator"})
        ratio = {"ratio_id": _ident(item.get("ratio_id"), f"{where}.ratio_id", seen),
                 "label": _text(item.get("label"), f"{where}.label", MAX_LABEL)}
        for side in ("numerator", "denominator"):
            if item.get(side) not in by_metric:
                raise ContractError(f"{where}.{side}", "must be the metric_id of a metric sent")
            ratio[side] = item[side]
        ratios.append(ratio)

    series = []
    for n, item in enumerate(_list(body.get("series"), "series", MAX_SERIES)):
        where = f"series[{n}]"
        item = _fields(item, where, {"series_id", "label", "unit", "definition", "points"})
        points = []
        for k, point in enumerate(_list(item.get("points"), f"{where}.points", MAX_POINTS,
                                        required=True)):
            point = _fields(point, f"{where}.points[{k}]", {"period", "value"})
            points.append({"period": _text(point.get("period"), f"{where}.points[{k}].period", 20),
                           "value": _number(point.get("value"), f"{where}.points[{k}].value")})
        series.append({
            "series_id": _ident(item.get("series_id"), f"{where}.series_id", seen),
            "label": _text(item.get("label"), f"{where}.label", MAX_LABEL),
            "unit": _text(item.get("unit"), f"{where}.unit", 50),
            "definition": _text(item.get("definition"), f"{where}.definition", MAX_DEFINITION,
                                required=False),
            "points": points,
        })

    skills = []
    for n, item in enumerate(_list(body.get("skill_gaps"), "skill_gaps", MAX_SKILLS)):
        where = f"skill_gaps[{n}]"
        item = _fields(item, where, {"skill_id", "skill", "required_level", "current_level",
                                     "level_scale", "people_below", "people_assessed"})
        skill = {
            "skill_id": _ident(item.get("skill_id"), f"{where}.skill_id", seen),
            "skill": _text(item.get("skill"), f"{where}.skill", MAX_LABEL),
            "required_level": _number(item.get("required_level"), f"{where}.required_level"),
            "current_level": _number(item.get("current_level"), f"{where}.current_level"),
            "level_scale": _text(item.get("level_scale"), f"{where}.level_scale", 200),
        }
        for optional in ("people_below", "people_assessed"):
            if item.get(optional) is not None:
                skill[optional] = _number(item.get(optional), f"{where}.{optional}")
        skills.append(skill)

    references = []
    for n, item in enumerate(_list(body.get("references"), "references", MAX_REFERENCES)):
        where = f"references[{n}]"
        item = _fields(item, where, {"ref_id", "title", "text"})
        references.append({
            "ref_id": _ident(item.get("ref_id"), f"{where}.ref_id", seen),
            "title": _text(item.get("title"), f"{where}.title", 300),
            "text": _text(item.get("text"), f"{where}.text", MAX_REFERENCE_TEXT),
        })

    if not (metrics or series or skills):
        raise ContractError("metrics", "at least one of metrics, series or skill_gaps is needed")

    task_out = {
        "task": task,
        "question": question,
        "user_ref": _ref(body.get("user_ref"), "user_ref"),
        "scope": {"label": _text(scope.get("label"), "scope.label", MAX_LABEL, required=False),
                  "ref": _ref(scope.get("ref"), "scope.ref")},
        "period": {"from": start.isoformat(), "to": end.isoformat(),
                   "label": _text(period.get("label"), "period.label", 100, required=False)},
        "metrics": metrics, "ratios": ratios, "series": series,
        "skill_gaps": skills, "references": references,
    }
    task_out["language"] = language if language != "auto" else _guess_language(task_out)
    task_out["derived"] = derive(task_out)
    return task_out


def _guess_language(task: dict) -> str:
    sample = task["question"] or " ".join(m["label"] for m in task["metrics"]) + " ".join(
        s["skill"] for s in task["skill_gaps"]) + " ".join(s["label"] for s in task["series"])
    letters = [c for c in sample if c.isalpha()]
    if not letters:
        return "th"
    return "th" if sum(1 for c in letters if _THAI.match(c)) >= len(letters) * 0.3 else "en"


# --------------------------------------------------------------------------
# Arithmetic, done here
# --------------------------------------------------------------------------

def _round(value: float) -> float | int:
    rounded = round(value, 1)
    return int(rounded) if rounded == int(rounded) else rounded


def derive(task: dict[str, Any]) -> list[dict[str, Any]]:
    """Every figure a report may need that is not one the LMS sent.

    Computed here, never by the model, and returned to the LMS with the
    formula, so a reader can check each one.
    """
    by_metric = {m["metric_id"]: m for m in task["metrics"]}
    out = []
    for ratio in task["ratios"]:
        top, bottom = by_metric[ratio["numerator"]], by_metric[ratio["denominator"]]
        if bottom["value"] == 0:
            continue  # undefined; the report cannot use it, and is not given it
        out.append({"id": ratio["ratio_id"], "label": ratio["label"],
                    "value": _round(top["value"] / bottom["value"] * 100), "unit": "%",
                    "formula": f"{ratio['numerator']} / {ratio['denominator']} x 100"})
    for line in task["series"]:
        points = line["points"]
        if len(points) < 2:
            continue
        first, last = points[0], points[-1]
        change = last["value"] - first["value"]
        out.append({"id": f"{line['series_id']}.change", "label": f"{line['label']}: change",
                    "value": _round(abs(change)), "unit": line["unit"],
                    "direction": "up" if change > 0 else "down" if change < 0 else "flat",
                    "formula": f"{last['period']} - {first['period']}"})
        if first["value"]:
            out.append({"id": f"{line['series_id']}.change_pct",
                        "label": f"{line['label']}: change in percent",
                        "value": _round(abs(change) / abs(first["value"]) * 100), "unit": "%",
                        "direction": "up" if change > 0 else "down" if change < 0 else "flat",
                        "formula": f"({last['period']} - {first['period']}) / {first['period']} x 100"})
    for skill in task["skill_gaps"]:
        out.append({"id": f"{skill['skill_id']}.gap", "label": f"{skill['skill']}: gap",
                    "value": _round(skill["required_level"] - skill["current_level"]),
                    "unit": "levels", "formula": "required_level - current_level"})
        if skill.get("people_below") is not None and skill.get("people_assessed"):
            out.append({"id": f"{skill['skill_id']}.below_pct",
                        "label": f"{skill['skill']}: share below the required level",
                        "value": _round(skill["people_below"] / skill["people_assessed"] * 100),
                        "unit": "%", "formula": "people_below / people_assessed x 100"})
    return out


def values(task: dict[str, Any]) -> dict[str, list[str]]:
    """Each figure that may appear in a report, and the ids it came from."""
    found: dict[str, list[str]] = {}

    def add(value: Any, source: str) -> None:
        key = f"{float(value):g}"
        found.setdefault(key, [])
        if source not in found[key]:
            found[key].append(source)

    for metric in task["metrics"]:
        add(metric["value"], metric["metric_id"])
    for line in task["series"]:
        for point in line["points"]:
            add(point["value"], line["series_id"])
    for skill in task["skill_gaps"]:
        for name in ("required_level", "current_level", "people_below", "people_assessed"):
            if skill.get(name) is not None:
                add(skill[name], skill["skill_id"])
    for derived in task["derived"]:
        add(derived["value"], derived["id"])
    return found


def _context_numbers(task: dict[str, Any]) -> set[str]:
    """Figures that may appear without being data: dates and periods, the
    scale a level is measured on, and anything in the labels, definitions,
    question or references (a reference may say "at least 80 percent")."""
    texts = [task["question"], task["scope"]["label"], task["period"]["label"]]
    texts += [m["label"] + " " + m["unit"] + " " + m["definition"] for m in task["metrics"]]
    texts += [r["label"] for r in task["ratios"]]
    texts += [s["label"] + " " + s["unit"] + " " + s["definition"] + " "
              + " ".join(p["period"] for p in s["points"]) for s in task["series"]]
    texts += [s["skill"] + " " + s["level_scale"] for s in task["skill_gaps"]]
    texts += [r["title"] + " " + r["text"] for r in task["references"]]
    allowed = set(_figures(" ".join(texts)))
    for day in (task["period"]["from"], task["period"]["to"]):
        year, month, date = (int(part) for part in day.split("-"))
        # A Thai reader expects the Buddhist year; both are the same date.
        allowed |= {f"{year:g}", f"{year + 543:g}", f"{month:g}", f"{date:g}"}
    return allowed


def _figures(text: str) -> list[str]:
    text = text.translate(_THAI_DIGITS)
    text = _GROUPED.sub(lambda m: m.group(0).replace(",", ""), text)
    text = guard.strip_list_markers(text)
    return [f"{float(n):g}" for n in _NUMBER.findall(text)]


# --------------------------------------------------------------------------
# What the model is shown
# --------------------------------------------------------------------------

def material(task: dict[str, Any]) -> tuple[str, str]:
    tag = "data-" + secrets.token_hex(6)
    data = {
        "scope": task["scope"]["label"],
        "period": {k: v for k, v in task["period"].items() if v},
        "metrics": [{k: m[k] for k in ("metric_id", "label", "value", "unit", "definition")}
                    for m in task["metrics"]],
        "computed_figures": [{k: d[k] for k in d if k != "formula"} for d in task["derived"]],
        "series": task["series"],
        "skill_gaps": task["skill_gaps"],
    }
    parts = [f"STATISTICS supplied by the learning platform, inside <{tag}> tags:",
             f"<{tag}>", json.dumps(data, ensure_ascii=False, indent=1).replace(tag, "x"),
             f"</{tag}>"]
    for reference in task["references"]:
        parts.append(f'<{tag} reference_id="{reference["ref_id"]}" '
                     f'title="{reference["title"].replace(chr(34), chr(39))}">\n'
                     f'{reference["text"].replace(tag, "x")}\n</{tag}>')
    # Said in the message as well as in the rules: told only "cover the skill
    # gaps", gpt-4o-mini wrote "there are no skill gaps" with nothing to cite
    # every time none were sent, and every such report was refused.
    absent = [name for name, present in (("skill_gaps", task["skill_gaps"]),
                                         ("series", task["series"]),
                                         ("references", task["references"])) if not present]
    if absent:
        parts.append(f"\nNOT SUPPLIED (write no section about these, and report on the "
                     f"rest; this alone is not insufficient data): {', '.join(absent)}")
    if task["question"]:
        parts.append(f"\nQUESTION:\n{task['question']}")
    parts.append(f"\nWRITE THE REPORT IN: {guard.LANGUAGE_NAMES[task['language']]}")
    return "\n".join(parts), tag


# --------------------------------------------------------------------------
# What came back
# --------------------------------------------------------------------------

def check(reply: dict[str, Any] | None, task: dict[str, Any]) -> tuple[dict | None, str]:
    """A verified report, or None and the fault, phrased for the retry."""
    if reply is None:
        return None, "Your reply was not a JSON object in the required format."
    status = reply.get("status")
    if status not in ("answered", "insufficient"):
        return None, 'status must be "answered" or "insufficient".'

    known = values(task)
    allowed = set(known) | _context_numbers(task)
    ids = ({m["metric_id"] for m in task["metrics"]} | {s["series_id"] for s in task["series"]}
           | {s["skill_id"] for s in task["skill_gaps"]} | {d["id"] for d in task["derived"]}
           | {r["ref_id"] for r in task["references"]})

    # The same link check as every other endpoint. A link may be repeated
    # from a reference document; any other was made up.
    # Exact links, not substrings: "https://intranet.example" is not
    # supplied just because ".../policy" was.
    supplied_links = set(guard.links_in(" ".join(r["text"] for r in task["references"])))

    def clean(text: str, where: str) -> tuple[str, str]:
        invented_links = [link for link in guard.links_in(text) if link not in supplied_links]
        if invented_links:
            return "", (f"{where} contains a web address that was not supplied: "
                        f"{invented_links[0]}.")
        invented = [n for n in _figures(text) if n not in allowed]
        if invented:
            return "", (f"{where} contains figures that were not supplied or computed: "
                        f"{', '.join(dict.fromkeys(invented))}. Use only the values given, "
                        "exactly as given, and the computed_figures.")
        return text, ""

    if status == "insufficient":
        missing = reply.get("missing")
        missing = missing.strip()[:300] if isinstance(missing, str) else ""
        missing, fault = clean(missing, "missing")
        if fault:
            return None, fault
        fault = guard.language_fault([missing], task["language"])
        if fault:
            return None, fault
        sentence = {"th": "ข้อมูลสถิติที่ส่งมาไม่เพียงพอ",
                    "en": "The statistics supplied are not enough"}[task["language"]]
        return {"status": "insufficient", "sections": [],
                "answer": sentence + (f": {missing}" if missing else ""),
                "missing": missing}, ""

    sections = reply.get("sections")
    if not isinstance(sections, list) or not sections:
        return None, "sections must be a non-empty list."
    if len(sections) > MAX_SECTIONS:
        return None, f"at most {MAX_SECTIONS} sections."

    out = []
    for index, section in enumerate(sections):
        where = f"section {index + 1}"
        if not isinstance(section, dict):
            return None, f"{where} must be an object."
        heading = section.get("heading") if isinstance(section.get("heading"), str) else ""
        text = section.get("text")
        if not isinstance(text, str) or not text.strip():
            return None, f"{where} needs text."
        refs = section.get("refs")
        if not isinstance(refs, list) or not refs or not all(isinstance(r, str) for r in refs):
            return None, (f"{where} needs refs: the ids of the data it rests on. If it "
                          "rests on no data that was supplied, leave the section out.")
        unknown = [r for r in refs if r not in ids]
        if unknown:
            return None, f"{where} names {unknown[0]}, which is not the id of anything supplied."
        heading, fault = clean(heading.strip(), f"{where} heading")
        if fault:
            return None, fault
        text, fault = clean(text.strip(), where)
        if fault:
            return None, fault
        # Where each figure came from, worked out here rather than asked for,
        # and only among the data this section says it uses. Matching against
        # everything sent attached the 3 of "quarter 3" to a skill whose
        # required level happened to be 3.
        def cited(source):
            return any(r == source or r.startswith(source + ".") or source.startswith(r + ".")
                       for r in refs)
        figures = []
        for number in dict.fromkeys(_figures(text)):
            sources = [source for source in known.get(number, []) if cited(source)]
            if sources:
                figures.append({"value": number, "sources": sources})
        out.append({"heading": heading, "text": text, "refs": list(dict.fromkeys(refs)),
                    "figures": figures})

    fault = guard.language_fault([s["heading"] + "\n" + s["text"] for s in out],
                                 task["language"])
    if fault:
        return None, fault
    return {"status": "answered", "sections": out, "answer": "", "missing": ""}, ""
