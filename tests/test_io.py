# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from assert_ai.core.io import append_jsonl_row, load_json, load_jsonl


class LoadJsonlTest(unittest.TestCase):
    def test_load_jsonl_skips_bad_lines_with_warning(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "data.jsonl"
            path.write_text(
                '{"a": 1}\nnot json\n{"b": 2}\n',
                encoding="utf-8",
            )
            with self.assertLogs("assert_ai.core.io", level="WARNING"):
                rows = load_jsonl(path)
            self.assertEqual(len(rows), 2)

    def test_load_jsonl_returns_empty_for_missing_file(self) -> None:
        result = load_jsonl(Path("/tmp/nonexistent.jsonl"))
        self.assertEqual(result, [])

    def test_resume_keeps_only_complete_artifact_records(self) -> None:
        complete = b'{"id":"prior"}\r\n'
        tails = (b'{"id":', b'{"id":"\xe2\x82', b'{"id":"' + b"x" * 70_000)
        for tail in tails:
            with self.subTest(tail_bytes=len(tail)), TemporaryDirectory() as tmp_dir:
                path = Path(tmp_dir) / "inference_set.jsonl"
                path.write_bytes(complete + tail)
                with self.assertLogs("assert_ai.core.io", level="WARNING"):
                    self.assertEqual(load_jsonl(path), [{"id": "prior"}])
                with self.assertLogs("assert_ai.core.io", level="WARNING"):
                    append_jsonl_row(path, {"id": "resumed"})
                content = path.read_bytes()
                self.assertTrue(content.startswith(complete))
                self.assertEqual(
                    [json.loads(line) for line in content.splitlines()],
                    [{"id": "prior"}, {"id": "resumed"}],
                )

    def test_append_preserves_a_complete_row_without_its_newline(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "scores.jsonl"
            path.write_bytes(b'{"id":"prior"}')
            append_jsonl_row(path, {"id": "resumed"})
            self.assertEqual(load_jsonl(path), [{"id": "prior"}, {"id": "resumed"}])

    def test_load_jsonl_strict_rejects_missing_file_and_directory(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            with self.assertRaises(FileNotFoundError):
                load_jsonl(root / "missing.jsonl", strict=True)
            with self.assertRaisesRegex(ValueError, "Expected JSONL file, not directory"):
                load_jsonl(root, strict=True)

    def test_load_jsonl_strict_preserves_line_numbers_across_blank_lines(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "data.jsonl"
            path.write_text('{"a": 1}\n\nnot json\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, r"Invalid JSONL .* on line 3"):
                load_jsonl(path, strict=True)
            with self.assertLogs("assert_ai.core.io", level="WARNING"):
                self.assertEqual(load_jsonl(path, strict=False), [{"a": 1}])

    def test_load_jsonl_strict_rejects_non_finite_constants_and_non_objects(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            for constant in ("NaN", "Infinity", "-Infinity"):
                with self.subTest(constant=constant):
                    path = root / f"{constant}.jsonl"
                    path.write_text(f'{{"ok": 1}}\n{{"bad": {constant}}}\n', encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, r"Invalid JSONL .* on line 2"):
                        load_jsonl(path, strict=True)

            non_obj = root / "non_obj.jsonl"
            non_obj.write_text('{"ok": 1}\n\n[1, 2]\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, r"Expected JSON object .* on line 3"):
                load_jsonl(non_obj, strict=True)

    def test_load_jsonl_strict_omits_raw_line_content_from_error(self) -> None:
        raw_record_marker = "UNREDACTED-LINE-MARKER-9F42"
        cases = (
            ("broken-json", f'{{"field": "{raw_record_marker}"\n'.encode()),
            ("invalid-utf8", f'{{"field": "{raw_record_marker}", "x": "'.encode() + b"\xe2\x82"),
            ("non-object", f'"{raw_record_marker}"\n'.encode()),
            ("non-finite", f'{{"field": "{raw_record_marker}", "score": NaN}}\n'.encode()),
        )
        with TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            for name, payload in cases:
                with self.subTest(case=name):
                    path = root / f"{name}.jsonl"
                    path.write_bytes(payload)
                    with self.assertRaises(ValueError) as ctx:
                        load_jsonl(path, strict=True)
                    self.assertNotIn(raw_record_marker, str(ctx.exception))


class LoadJsonTest(unittest.TestCase):
    def test_load_json_returns_none_for_missing_file(self) -> None:
        result = load_json(Path("/tmp/nonexistent.json"))
        self.assertIsNone(result)

    def test_load_json_raises_on_corrupt_file(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "bad.json"
            path.write_text("not json at all", encoding="utf-8")
            with self.assertRaises(json.JSONDecodeError):
                load_json(path)


if __name__ == "__main__":
    unittest.main()
