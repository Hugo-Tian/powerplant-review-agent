"""Offline source, quote and number checks for one agent run. Apache-2.0."""
import argparse
import json
import re
import sys
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

_NUMBER = re.compile(
    r"[+\-−]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)(?:[eE][+\-]?\d+)?[%％]?"
)


def _parse(token):
    normalized = token.replace(",", "").replace("−", "-")
    return Decimal(normalized.rstrip("%％")), token.endswith(("%", "％"))


def _matches(token, values):
    try:
        target, percent = _parse(token)
    except InvalidOperation:
        return False
    for value, unit in values:
        if unit != percent or target.is_signed() != value.is_signed():
            continue
        if value == target:
            return True
        # Preserve exact counts. Only decimal claims may shorten higher precision.
        if "." in token and target.as_tuple().exponent < 0:
            try:
                if value.quantize(target, rounding=ROUND_HALF_UP) == target:
                    return True
            except InvalidOperation:
                continue
    return False


def missing_numbers(fact: str, output: str, *, allowed=()) -> list[str]:
    """Return unmatched claim tokens in order. No implicit domain thresholds."""
    tokens = [token for token in _NUMBER.findall(fact) if token not in allowed]
    if not tokens:
        return []
    values = set()
    for token in _NUMBER.findall(output):
        try:
            values.add(_parse(token))
        except InvalidOperation:
            continue
    return [token for token in tokens if not _matches(token, values)]


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def verify(payload: dict) -> dict:
    """Require a host-provided map of successful invocation IDs to returned text."""
    if not isinstance(payload, dict):
        raise ValueError("expected a JSON object")
    outputs = payload.get("outputs")
    evidence = payload.get("evidence")
    if not isinstance(outputs, dict) or not all(_text(k) and _text(v) for k, v in outputs.items()):
        raise ValueError("outputs must map nonempty source IDs to nonempty text")
    if not isinstance(evidence, list) or not evidence:
        raise ValueError("evidence must be a nonempty list")
    checks = []
    for i, item in enumerate(evidence):
        if not isinstance(item, dict) or not _text(item.get("tool")) or not _text(item.get("fact")):
            raise ValueError(f"evidence[{i}] requires nonempty tool and fact strings")
        if "quote" in item and not _text(item["quote"]):
            raise ValueError(f"evidence[{i}].quote must be nonempty text")
        key = item["tool"]
        row = {"index": i, "tool": key}
        if key not in outputs:
            row["status"] = "unknown_source"
        else:
            output = outputs[key]
            quote = item.get("quote")
            if quote is not None and quote not in output:
                row["status"] = "quote_mismatch"
            else:
                missing = missing_numbers(item["fact"], quote or output)
                row["status"] = "missing_numbers" if missing else "ok"
                if missing:
                    row["missing"] = missing
        checks.append(row)
    return {"needs_review": any(row["status"] != "ok" for row in checks), "checks": checks}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", nargs="?", help="UTF-8 JSON file (default stdin)")
    args = parser.parse_args()
    try:
        if args.file:
            with open(args.file, encoding="utf-8-sig") as stream:
                payload = json.load(stream)
        else:
            payload = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
        result = verify(payload)
    except (ValueError, OSError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 2
    print(json.dumps(result))
    return int(result["needs_review"])


if __name__ == "__main__":
    sys.exit(main())
