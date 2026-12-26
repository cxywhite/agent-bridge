"""Offline release verification with fresh fixtures, without invoking Git."""
from pathlib import Path
from unittest import TestCase

from agent_bridge.release import build, create, valid_files, verify
from support import fixture


class ReleaseTests(TestCase):
    commit = "a" * 40
    files = {"bridge.py": b"# demo\n", "tests/run.py": b"# test\n",
             "pyproject.toml": b"[project]\n", ".gitignore": b"*\n"}

    def setUp(self):
        self.folder = fixture() / "bundle"
        self.report = build(self.folder, self.commit, self.files)
        self.digest = self.report["manifest_sha256"]

    def test_round_trip(self):
        self.assertEqual(verify(self.folder, self.commit, self.digest), self.report)
        self.assertEqual(self.report["verified_files"], len(self.files))

    def test_issue_template_is_included_by_exact_name(self):
        root = Path(__file__).resolve().parents[1]
        names = (".github/ISSUE_TEMPLATE/feedback.md", ".github/pull_request_template.md")
        for name in names:
            with self.subTest(name=name):
                template = (root / name).read_text(encoding="utf-8")
                self.assertIn("!/" + name, (root / ".gitignore").read_text(encoding="utf-8").splitlines())
                if name.endswith("feedback.md"):
                    start, header, body = template.split("---\n", 2)
                    self.assertEqual(start, "")
                    for key in ("name", "about", "title"):
                        self.assertRegex(header, rf'(?m)^{key}: "[^"\n]+"$')
                    self.assertIn("## ", body)
                else:
                    self.assertIn("## Change", template)
                valid_files([*self.files, name])
        for other in ("private.md", "feedback.md.bak", "feedback.yml"):
            with self.subTest(other=other), self.assertRaisesRegex(ValueError, "outside_release_scope"):
                valid_files([*self.files, ".github/ISSUE_TEMPLATE/" + other])
        with self.assertRaisesRegex(ValueError, "outside_release_scope"):
            valid_files([*self.files, ".github/pull_request_template.txt"])

    def test_no_reuse(self):
        with self.assertRaises(FileExistsError):
            build(self.folder, self.commit, self.files)
        self.assertEqual(verify(self.folder, self.commit, self.digest), self.report)

    def test_reviewed_visuals_round_trip_without_opening_asset_scope(self):
        root = Path(__file__).resolve().parents[1]
        names = ("docs/assets/task-receipt.svg", "docs/assets/task-receipt-mobile.svg")
        files = dict(self.files)
        for name in names:
            self.assertIn("!/" + name, (root / ".gitignore").read_text(encoding="utf-8").splitlines())
            files[name] = (root / name).read_bytes()
        folder = fixture() / "visuals"
        report = build(folder, self.commit, files)
        self.assertEqual(verify(folder, self.commit, report["manifest_sha256"]), report)
        for name in ("docs/assets/private.svg", "docs/assets/task-receipt.html",
                     "docs/assets/task-receipt.svg.bak", "docs/assets/task-receipt/secret.svg"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "outside_release_scope"):
                valid_files([*self.files, name])

    def test_wrong_commit_or_digest(self):
        with self.assertRaisesRegex(ValueError, "wrong_release"):
            verify(self.folder, "b" * 40, self.digest)
        with self.assertRaisesRegex(ValueError, "manifest_digest"):
            verify(self.folder, self.commit, "0" * 64)

    def test_private_or_ambiguous_path(self):
        for name in (".local/registry.json", "../bridge.py", "tests/AUX.py",
                     "src/agent_bridge/../x.py", "tests/RUN.py"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                valid_files([*self.files, name])

    def test_extra_file(self):
        create(self.folder / "source" / "tests" / "extra.py", b"extra")
        with self.assertRaisesRegex(ValueError, "unexpected_file"):
            verify(self.folder, self.commit, self.digest)

    def test_incomplete_or_changed_source(self):
        for missing in (True, False):
            other = fixture() / "copy"
            source = other / "source"
            (source / "tests").mkdir(parents=True)
            create(other / "manifest.json", (self.folder / "manifest.json").read_bytes())
            for name, raw in self.files.items():
                if name == "bridge.py":
                    if missing:
                        continue
                    raw = b"# diff\n"
                create(source / name, raw)
            with self.assertRaisesRegex(ValueError, "missing_file" if missing else "file_mismatch"):
                verify(other, self.commit, self.digest)
