"""Regression coverage for downloaded GGUF variants omitted by Caplift."""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from caplift_ui.models import AvailableModel, RegistryView, WrappedModel, derive_wrapper_id
from caplift_ui.parser import parse_registry_json
from caplift_ui.quantized import merge_quantized_models


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "lms_ls_synthetic.json"


def lms_entries():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class QuantizedDiscoveryTests(unittest.TestCase):
    def test_registry_parser_preserves_tagged_key(self):
        entry = lms_entries()[0]
        view = parse_registry_json(json.dumps({"availableModels": [entry]}))
        self.assertEqual(view.available[0].model_key, entry["modelKey"])

    def test_untagged_wrapper_id_convention_unchanged(self):
        self.assertEqual(derive_wrapper_id("granite-4.2-30b"), "local/granite-4-2-30b")
        self.assertEqual(
            derive_wrapper_id("example/repo/model-Q4_K_M.gguf"),
            "local/repo",
        )

    def test_same_model_different_quants_have_distinct_ids(self):
        entries = lms_entries()
        q4 = derive_wrapper_id(entries[0]["modelKey"])
        q8 = derive_wrapper_id(entries[1]["modelKey"])
        self.assertNotEqual(q4, q8)
        self.assertEqual(q4, "local/gemma4-12b-qat-example-q4-k-m")
        self.assertNotIn("@", q8)

    def test_tagged_keys_with_file_segments_keep_distinct_quants(self):
        q4 = derive_wrapper_id("example@q4_k_m/owner/repo/model-Q4_K_M.gguf")
        q8 = derive_wrapper_id("example@q8_0/owner/repo/model-Q8_0.gguf")
        self.assertNotEqual(q4, q8)
        self.assertNotIn("@", q4)

    def test_supplement_keeps_all_keys_and_metadata(self):
        entries = lms_entries()
        merged = merge_quantized_models(RegistryView(), entries)
        self.assertEqual({m.model_key for m in merged.available}, {e["modelKey"] for e in entries})
        model = next(m for m in merged.available if m.model_key == entries[0]["modelKey"])
        self.assertEqual(model.path, entries[0]["path"])
        self.assertEqual(model.suggested_hf_repo, "example/Gemma4-12B-QAT-GGUF")
        self.assertEqual(model.base_model_id, "google/gemma-4-12b-qat")
        self.assertEqual(len({m.suggested_wrapper_id for m in merged.available}), 4)

    def test_same_path_alias_is_not_added(self):
        entries = lms_entries()
        original = AvailableModel("existing-key", path=entries[0]["path"].upper())
        merged = merge_quantized_models(RegistryView(available=(original,)), entries)
        self.assertEqual(len(merged.available), 4)
        self.assertIs(merged.available[0], original)
        self.assertNotIn(entries[0]["modelKey"], {m.model_key for m in merged.available})

    def test_wrapped_key_and_its_alias_are_not_added(self):
        entries = lms_entries()
        wrapped = WrappedModel("local/wrapped", model_key=entries[0]["modelKey"])
        alias = dict(entries[0], modelKey="another-key@q4_k_m")
        merged = merge_quantized_models(RegistryView(wrapped=(wrapped,)), [alias, *entries])
        self.assertEqual(len(merged.available), 3)
        self.assertEqual(merged.wrapped, (wrapped,))

    def test_ignores_untagged_virtual_non_llm_and_non_gguf(self):
        entries = [
            {"modelKey": "untagged", "type": "llm", "path": "example/repo/model.gguf"},
            {"modelKey": "local/virtual@q4", "type": "llm", "path": "local/virtual@q4"},
            {"modelKey": "embed@q4", "type": "embedding", "path": "example/embed/model.gguf"},
            {"modelKey": "other@q4", "type": "llm", "path": "example/other/model.safetensors"},
        ]
        self.assertEqual(merge_quantized_models(RegistryView(), entries), RegistryView())

    def test_existing_wrapper_ids_are_reserved(self):
        entry = lms_entries()[0]
        reserved = derive_wrapper_id(entry["modelKey"])
        wrapped = WrappedModel(reserved, model_key="unrelated")
        result = merge_quantized_models(RegistryView(wrapped=(wrapped,)), [entry])
        self.assertEqual(result.available[0].suggested_wrapper_id, reserved + "-2")

    def test_same_normalized_id_is_disambiguated_consistently(self):
        entries = [
            {"modelKey": "example@q4_k_m", "type": "llm", "path": "example/repo/a.gguf"},
            {"modelKey": "example@q4-k-m", "type": "llm", "path": "example/repo/b.gguf"},
        ]
        first = merge_quantized_models(RegistryView(), entries)
        second = merge_quantized_models(RegistryView(), list(reversed(entries)))
        self.assertEqual(first, second)
        self.assertEqual(len({m.suggested_wrapper_id for m in first.available}), 2)


if __name__ == "__main__":
    unittest.main()
