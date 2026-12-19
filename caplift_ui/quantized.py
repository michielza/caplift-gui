"""Supplement Caplift's listing with downloaded GGUF quantization variants."""
from __future__ import annotations

import json
from dataclasses import replace
from typing import Any, Mapping, Sequence

from .models import RegistryView, derive_hf_repo, derive_wrapper_id
from .parser import parse_registry_json
from .templates import suggest_gemma4_template


def merge_quantized_models(
    registry: RegistryView, lms_entries: Sequence[Mapping[str, Any]]
) -> RegistryView:
    """Add concrete tagged LLM files omitted by Caplift 0.2.0.

    LM Studio uses the full model key, including its quantization tag, to
    identify each variant. Keep that key intact for Preview and Create.
    """
    wrapped_keys = {
        key.casefold()
        for row in registry.wrapped
        for key in (row.model_key, row.wrapper_model_id)
        if key
    }
    seen_keys = wrapped_keys | {row.model_key.casefold() for row in registry.available}
    seen_paths = {
        row.path.replace("\\", "/").casefold()
        for row in registry.available
        if row.path
    }
    reserved_ids = {
        row.suggested_wrapper_id.casefold() for row in registry.available
    } | {row.wrapper_model_id.casefold() for row in registry.wrapped}

    # Parse metadata using the same aliases and data model as Caplift's output.
    # Only entries with an actual LM Studio key can be supplemented.
    entries = [
        entry for entry in lms_entries
        if isinstance(entry.get("modelKey"), str)
        and entry.get("type") in (None, "llm")
    ]
    candidates = parse_registry_json(json.dumps({"availableModels": entries})).available
    for row in candidates:
        if row.model_key.casefold() in wrapped_keys and row.path:
            seen_paths.add(row.path.replace("\\", "/").casefold())

    added = []
    for row in sorted(candidates, key=lambda model: model.model_key.casefold()):
        key = row.model_key.casefold()
        path = (row.path or "").replace("\\", "/").casefold()
        if (
            "@" not in key
            or not key.partition("@")[2]
            or key == path
            or not derive_hf_repo(row.path)
            or key in seen_keys
            or path in seen_paths
        ):
            continue
        wrapper = derive_wrapper_id(row.model_key)
        candidate = wrapper
        suffix = 2
        while candidate.casefold() in reserved_ids:
            candidate = f"{wrapper}-{suffix}"
            suffix += 1
        added.append(replace(
            row,
            wrapper_model_id=candidate,
            base_model_id=suggest_gemma4_template(row),
        ))
        seen_keys.add(key)
        seen_paths.add(path)
        reserved_ids.add(candidate.casefold())

    return RegistryView(available=registry.available + tuple(added), wrapped=registry.wrapped)
