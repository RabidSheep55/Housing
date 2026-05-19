"""Extract amenity flags from listing title + description with keyword/regex rules.

Imperfect — landlords describe properties inconsistently — but good enough as a filter.
"""
from __future__ import annotations

import re
from typing import Iterable

# Each feature: list of regex patterns (case-insensitive, word-boundary where it matters).
RULES: dict[str, list[str]] = {
    "outdoor_space":  [r"\bgarden\b", r"\bbalcon", r"\bterrace\b", r"\bpatio\b",
                       r"\broof\s*terrace\b", r"\bcourtyard\b", r"\boutdoor space\b"],
    "garden":         [r"\bgarden\b", r"\bcourtyard\b"],
    "balcony":        [r"\bbalcon"],
    "terrace":        [r"\bterrace\b", r"\broof\s*terrace\b"],
    "living_room":    [r"\bliving room\b", r"\blounge\b", r"\breception\b", r"\bsitting room\b"],
    "separate_kitchen": [r"\bseparate kitchen\b", r"\bfitted kitchen\b"],
    "dining_room":    [r"\bdining room\b", r"\bdiner\b\b", r"\bseparate dining\b"],
    "open_plan":      [r"\bopen[- ]plan\b"],
    "ensuite":        [r"\ben[- ]?suite\b"],
    "parking":        [r"\boff[- ]street parking\b", r"\bgarage\b", r"\bparking\b"],
    "lift":           [r"\blift\b", r"\belevator\b"],
    "porter":         [r"\bporter(ed)?\b", r"\bconcierge\b"],
    "gym":            [r"\bgym\b", r"\bfitness\b"],
    "bills_included": [r"\bbills included\b", r"\ball bills\b"],
    "furnished":      [r"\bfurnished\b"],
    "unfurnished":    [r"\bunfurnished\b"],
    "dishwasher":     [r"\bdishwasher\b"],
    "washing_machine":[r"\bwashing machine\b", r"\bwasher[- ]dryer\b"],
    "pets":           [r"\bpets? (allowed|considered|welcome|ok)\b", r"\bpet[- ]friendly\b"],
}

_COMPILED = {k: [re.compile(p, re.IGNORECASE) for p in v] for k, v in RULES.items()}

# Negations like "no garden", "no parking" — single token after "no/without/lacks"
_NEG = re.compile(r"\b(?:no|without|lacks?)\s+(garden|balcony|terrace|parking|lift|dishwasher)\b",
                  re.IGNORECASE)


def extract_features(*texts: str) -> dict[str, bool]:
    text = " \n ".join(t for t in texts if t)
    flags: dict[str, bool] = {}
    for feature, patterns in _COMPILED.items():
        flags[feature] = any(p.search(text) for p in patterns)

    for m in _NEG.finditer(text):
        word = m.group(1).lower()
        if word in flags:
            flags[word] = False
        if word == "garden":
            flags["outdoor_space"] = flags.get("balcony") or flags.get("terrace") or False

    if flags.get("furnished") and flags.get("unfurnished"):
        # Often "fully furnished or unfurnished" — leave both true; UI can decide.
        pass
    return flags


FEATURE_LABELS = {
    "outdoor_space":   "Outdoor space (any)",
    "garden":          "Garden",
    "balcony":         "Balcony",
    "terrace":         "Terrace",
    "living_room":     "Living / reception room",
    "separate_kitchen":"Separate kitchen",
    "dining_room":     "Dining room",
    "open_plan":       "Open-plan",
    "ensuite":         "En-suite",
    "parking":         "Parking",
    "lift":            "Lift",
    "porter":          "Porter / concierge",
    "gym":             "Gym",
    "bills_included":  "Bills included",
    "furnished":       "Furnished",
    "unfurnished":     "Unfurnished available",
    "dishwasher":      "Dishwasher",
    "washing_machine": "Washing machine",
    "pets":            "Pets allowed",
}
