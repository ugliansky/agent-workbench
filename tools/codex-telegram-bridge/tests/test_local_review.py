import tempfile
from pathlib import Path
import unittest

from local_review import file_review_preview


class LocalReviewPreviewTests(unittest.TestCase):
    def test_preview_is_complete_and_terminal_controls_are_escaped(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            change = {"path": str(workspace / "file.txt"), "kind": {"type": "add"}, "diff": "line\x1b\n"}
            preview = file_review_preview(workspace, {"itemId": "item"}, {
                "id": "item", "type": "fileChange", "status": "inProgress", "changes": [change],
            })
            self.assertIn("line\\u001b\\n", preview)
            self.assertNotIn("\x1b", preview)

    def test_ambiguous_path_move_delete_and_oversized_change_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            workspace.mkdir()
            outside = root / "outside"
            outside.mkdir()
            (workspace / "link").symlink_to(outside, target_is_directory=True)
            normal = {"path": str(workspace / "file.txt"), "kind": {"type": "add"}, "diff": "content"}
            for change in (
                {**normal, "path": str(workspace / "link" / "file.txt")},
                {**normal, "path": "relative.txt"},
                {**normal, "kind": {"type": "update", "move_path": str(outside / "new.txt")}},
                {**normal, "kind": {"type": "delete"}},
                {**normal, "diff": "x" * 17000},
            ):
                self.assertIsNone(file_review_preview(workspace, {"itemId": "item"}, {
                    "id": "item", "type": "fileChange", "status": "inProgress", "changes": [change],
                }))


if __name__ == "__main__":
    unittest.main()
