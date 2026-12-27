"""Sandbox entrypoint for predicted-perps-week-01 (Python 3.13, stdlib only).

Calm Strait Perps: the live bot (strategy.py) runs on the entrant's own
machine against predicted.gg. This sandbox program runs offline with no
secrets; its only scored job is to copy the bind-by-receipt file
PREDICTED.json from the repository root (/bot in the grader) to
/output/PREDICTED.json, byte for byte, so make.fun can verify the signed
receipt and read the agent's witnessed window from predicted.gg.

The copy is validated first: the file must be UTF-8 JSON within the
16,384-byte cap, carry a handle, an order whose client_order_id is the
deterministic mf1:<40-char base32> bind nonce, and a receipt with a
signature. Anything else fails loudly instead of emitting a bad bind.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import sys

NONCE_RE = re.compile(r"^mf1:[a-z2-7]{40}$")
MAX_BIND_BYTES = 16_384


def validate_bind(raw: bytes) -> dict:
    """Return the parsed bind document, or raise ValueError with the reason."""
    if len(raw) > MAX_BIND_BYTES:
        raise ValueError(f"PREDICTED.json is {len(raw)} bytes, over the {MAX_BIND_BYTES} cap")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"PREDICTED.json is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise ValueError("PREDICTED.json must hold a JSON object")
    handle = doc.get("handle")
    if not isinstance(handle, str) or not handle.strip():
        raise ValueError("PREDICTED.json is missing its agent handle")
    order = doc.get("order")
    receipt = doc.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise ValueError("PREDICTED.json must hold order and receipt objects")
    nonce = order.get("client_order_id")
    if not isinstance(nonce, str) or not NONCE_RE.match(nonce):
        raise ValueError("bind order client_order_id is not an mf1:<40-char base32> nonce")
    if receipt.get("client_order_id") != nonce:
        raise ValueError("receipt client_order_id does not match the bind order")
    if not receipt.get("signature"):
        raise ValueError("bind receipt carries no signature")
    if not receipt.get("agent_id"):
        raise ValueError("bind receipt carries no agent_id")
    return doc


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    src = bot_dir / "PREDICTED.json"
    dst = output_dir / "PREDICTED.json"
    try:
        raw = src.read_bytes()
    except OSError as exc:
        print(f"PREDICTED.json could not be read from {bot_dir}: {exc}", file=sys.stderr)
        return 1
    try:
        doc = validate_bind(raw)
    except ValueError as exc:
        print(f"PREDICTED.json failed validation: {exc}", file=sys.stderr)
        return 1
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        # Byte-identical copy: the grader runs this twice and compares.
        shutil.copyfile(src, dst)
    except OSError as exc:
        print(f"PREDICTED.json could not be copied to {output_dir}: {exc}", file=sys.stderr)
        return 1
    print(f"bound agent @{doc['handle']} -> {dst} ({len(raw)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
