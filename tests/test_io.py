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
