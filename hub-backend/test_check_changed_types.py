import unittest

from scripts.check_changed_types import new_diagnostics


def finding(path, line, message="Incompatible types"):
    return {"file": path, "line": line, "column": 4, "code": "assignment", "message": message}


class ChangedTypeDiagnosticTests(unittest.TestCase):
    def test_existing_diagnostic_follows_an_unchanged_line_and_rename(self):
        old, new = "app/old.py", "app/new.py"
        before, after = finding(old, 1), finding(new, 2)
        changes = [(old, new, b"row = None\n", b"# heading\nrow = None\n")]
        self.assertEqual(list(new_diagnostics([before], [after], changes)), [])

    def test_new_diagnostic_on_an_edited_line_is_reported(self):
        path = "app/example.py"
        before, after = finding(path, 1), finding(path, 1)
        changes = [(path, path, b"row = None\n", b"row = 4\n")]
        self.assertEqual(list(new_diagnostics([before], [after], changes)), [after])

    def test_new_diagnostic_in_an_unchanged_importer_is_reported(self):
        path = "app/importer.py"
        before, after = finding(path, 1), finding(path, 1, message="Missing import")
        self.assertEqual(list(new_diagnostics([before], [after], [])), [after])
