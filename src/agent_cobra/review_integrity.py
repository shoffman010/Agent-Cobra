"""Review integrity and strict JSON decoding shared with the trusted CI scripts."""

import json
import math
import re

STATES = {"complete", "degraded", "invalid", "failed"}
_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


def strict_json_loads(data: str | bytes) -> object:
    """Reject ambiguous keys and every non-finite JSON number, including overflow."""
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate_json_key")
            result[key] = value
        return result

    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("non_finite_json_number")
        return number

    def reject_constant(_value):
        raise ValueError("non_finite_json_number")

    return json.loads(
        data, object_pairs_hook=unique_object, parse_float=finite_float,
        parse_constant=reject_constant,
    )


def integrity(state: str, *reasons: str) -> dict:
    return {"state": state, "reasons": list(dict.fromkeys(reasons))}


def valid_integrity(value: object) -> bool:
    if not isinstance(value, dict) or value.keys() != {"state", "reasons"}:
        return False
    state, reasons = value["state"], value["reasons"]
    return (
        isinstance(state, str) and state in STATES
        and isinstance(reasons, list) and len(reasons) <= 32
        and all(isinstance(reason, str) and _CODE.fullmatch(reason) for reason in reasons)
        and len(reasons) == len(set(reasons))
        and (state == "complete") == (not reasons)
    )


def integrity_complete(review: dict) -> bool:
    value = review.get("review_integrity")
    return (
        valid_integrity(value) and value["state"] == "complete"
        and review.get("policy_review_complete") is True
    )


def valid_text(value: object, maximum: int, *, allow_blank: bool = False) -> bool:
    return (
        isinstance(value, str) and len(value) <= maximum
        and (allow_blank or bool(value.strip()))
        and not re.search(r"[\ud800-\udfff\x00]", value)
    )
