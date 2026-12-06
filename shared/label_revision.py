"""Identify the label inputs used by definition refinement."""

import hashlib
import json


def label_revision(label: dict) -> str:
    inputs = (
        label.get("label_id"),
        label.get("updated_at"),
        label["name"],
        label.get("description", ""),
        label.get("examples") or [],
    )
    return hashlib.sha256(json.dumps(inputs, ensure_ascii=False).encode()).hexdigest()
