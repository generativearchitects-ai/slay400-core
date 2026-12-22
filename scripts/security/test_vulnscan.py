"""Tests of vulnscan.py. Every package, identifier and checksum here is invented; nothing is fetched."""
import datetime
import hashlib
import tempfile
import unittest
from pathlib import Path

import vulnscan as v

TODAY = datetime.date(2027, 1, 15)


def match(ident, severity, name, version, fix_state="fixed", fix_versions=("2.0.0",), related=()):
    return {
        "vulnerability": {"id": ident, "severity": severity, "fix": {"state": fix_state, "versions": list(fix_versions)}},
        "relatedVulnerabilities": [{"id": r} for r in related],
        "artifact": {"name": name, "version": version},
    }


def document(*matches):
    return {"matches": list(matches), "descriptor": {"name": "grype", "version": "9.9.9",
            "db": {"status": {"built": "2027-01-15T00:00:00Z", "schemaVersion": "v6"}}}}


def write(folder, name, text):
    path = Path(folder) / name
    path.write_text(text, encoding="utf-8")
    return path


class ParseTest(unittest.TestCase):
    def test_reads_findings_tool_and_database(self):
        findings, info = v.parse_grype(document(match("CVE-0000-0001", "High", "invented-lib", "1.0.0")))
        self.assertEqual(1, len(findings))
        self.assertTrue(findings[0].blocking)
        self.assertEqual(("9.9.9", "2027-01-15T00:00:00Z"), (info.version, info.database_built))

    def test_duplicates_are_one_finding_and_unknown_severity_is_kept(self):
        findings, _ = v.parse_grype(document(match("CVE-0000-0002", "weird", "invented-lib", "1.0.0"),
                                             match("CVE-0000-0002", "weird", "invented-lib", "1.0.0")))
        self.assertEqual(["Unknown"], [f.severity for f in findings])

    def test_a_finding_without_fix_never_blocks(self):
        findings, _ = v.parse_grype(document(match("CVE-0000-0003", "Critical", "invented-lib", "1.0.0", "not-fixed", ())))
        self.assertFalse(findings[0].blocking)

    def test_lower_severity_with_fix_never_blocks(self):
        findings, _ = v.parse_grype(document(match("CVE-0000-0004", "Medium", "invented-lib", "1.0.0")))
        self.assertFalse(findings[0].blocking)

    def test_values_from_the_tool_are_cut_to_safe_characters(self):
        findings, _ = v.parse_grype(document(match("CVE-0000-0005", "High", "x|<b>\n::error::", "1")))
        self.assertNotRegex(findings[0].package, r"[|<>\n]")


class ExceptionsTest(unittest.TestCase):
    def load(self, text):
        with tempfile.TemporaryDirectory() as folder:
            return v.load_exceptions(write(folder, "exceptions.toml", text))

    def test_an_empty_file_is_fine(self):
        self.assertEqual(([], []), self.load("# nothing set aside\n"))

    def test_a_complete_exception_is_read(self):
        found, problems = self.load('[[exception]]\nid = "CVE-0000-0001"\nreason = "the code is not reachable, see x"\n'
                                    'until = 2027-03-31\n')
        self.assertEqual([], problems)
        self.assertEqual(datetime.date(2027, 3, 31), found[0].until)

    def test_an_exception_without_a_reason_fails(self):
        _, problems = self.load('[[exception]]\nid = "CVE-0000-0001"\nuntil = 2027-03-31\n')
        self.assertTrue(any("reason" in p for p in problems))

    def test_an_exception_without_a_date_fails(self):
        _, problems = self.load('[[exception]]\nid = "CVE-0000-0001"\nreason = "not reachable here"\n')
        self.assertTrue(any("until" in p for p in problems))

    def test_a_date_as_text_fails(self):
        _, problems = self.load('[[exception]]\nid = "CVE-0000-0001"\nreason = "not reachable here"\nuntil = "2027-03-31"\n')
        self.assertTrue(any("until" in p for p in problems))

    def test_a_missing_file_fails(self):
        _, problems = v.load_exceptions(Path("does-not-exist.toml"))
        self.assertTrue(problems)

    def test_an_unknown_key_fails(self):
        _, problems = self.load('[[exception]]\nid = "CVE-0000-0001"\nreason = "not reachable here"\nuntil = 2027-03-31\nx = 1\n')
        self.assertTrue(any("unknown key" in p for p in problems))

    def test_the_file_of_the_repository_is_valid(self):
        path = Path(__file__).resolve().parents[2] / ".github" / "vulnerability-exceptions.toml"
        self.assertEqual([], v.load_exceptions(path)[1])


class AssessTest(unittest.TestCase):
    def setUp(self):
        self.findings, _ = v.parse_grype(document(match("GHSA-aaaa-bbbb-cccc", "High", "invented-lib", "1.0.0",
                                                         related=("CVE-0000-0001",))))

    def test_an_exception_by_alias_sets_it_aside_until_its_date(self):
        exemption = v.Exemption("CVE-0000-0001", "not reachable here", datetime.date(2027, 1, 15))
        result = v.assess(self.findings, [exemption], TODAY)
        self.assertEqual([], result.blocking)
        self.assertEqual(1, len(result.set_aside))

    def test_after_its_date_the_finding_counts_again(self):
        exemption = v.Exemption("CVE-0000-0001", "not reachable here", datetime.date(2027, 1, 14))
        result = v.assess(self.findings, [exemption], TODAY)
        self.assertEqual(1, len(result.blocking))
        self.assertEqual(1, len(result.returned))


class PullRequestCheckTest(unittest.TestCase):
    """Acceptance criterion: a pull request that brings a vulnerable dependency is refused; shown with invented data."""

    def parse(self, *matches):
        return v.parse_grype(document(*matches))[0]

    def test_a_new_high_finding_with_a_fix_is_refused(self):
        head = self.parse(match("CVE-0000-0100", "High", "invented-parser", "1.2.3"))
        self.assertEqual(["CVE-0000-0100"], [f.id for f in v.new_blocking(head, [], [], TODAY)])

    def test_a_finding_main_already_has_is_not_refused(self):
        both = self.parse(match("CVE-0000-0100", "Critical", "invented-parser", "1.2.3"))
        self.assertEqual([], v.new_blocking(both, both, [], TODAY))

    def test_the_same_vulnerability_in_another_version_is_new(self):
        head = self.parse(match("CVE-0000-0100", "Critical", "invented-parser", "1.2.4"))
        base = self.parse(match("CVE-0000-0100", "Critical", "invented-parser", "1.2.3"))
        self.assertEqual(1, len(v.new_blocking(head, base, [], TODAY)))

    def test_new_findings_without_fix_or_of_lower_severity_pass(self):
        head = self.parse(match("CVE-0000-0101", "Critical", "invented-parser", "1.0", "not-fixed", ()),
                          match("CVE-0000-0102", "Medium", "invented-parser", "1.0"))
        self.assertEqual([], v.new_blocking(head, [], [], TODAY))

    def test_an_exception_in_force_lets_it_pass(self):
        head = self.parse(match("CVE-0000-0100", "High", "invented-parser", "1.2.3"))
        exemption = v.Exemption("CVE-0000-0100", "not reachable here", datetime.date(2027, 6, 1))
        self.assertEqual([], v.new_blocking(head, [], [exemption], TODAY))


class VerdictTest(unittest.TestCase):
    def release(self, tag, *matches, newest=False):
        findings, _ = v.parse_grype(document(*matches))
        target = v.TargetResult(name="archive", label="x", scanned=True, assessment=v.assess(findings, [], TODAY))
        return v.ReleaseResult(tag=tag, version=tag[1:], published_at="2027-01-01T00:00:00Z", prerelease=False,
                               newest=newest, targets=[target])

    def test_only_the_newest_release_decides(self):
        newest = self.release("v2", newest=True)
        old = self.release("v1", match("CVE-0000-0200", "Critical", "invented-lib", "1.0"))
        self.assertEqual([], v.verdict([newest, old]))

    def test_a_blocking_finding_in_the_newest_makes_it_red(self):
        newest = self.release("v2", match("CVE-0000-0200", "Critical", "invented-lib", "1.0"), newest=True)
        self.assertEqual(1, len(v.verdict([newest])))

    def test_the_report_names_a_release_that_was_not_scanned(self):
        newest = self.release("v2", newest=True)
        newest.targets.append(v.TargetResult(name="pcml-bom", label="bom", reason="not on Maven Central"))
        text = v.render_markdown([newest], None, [], "o/r", "now", 0)
        self.assertIn("not scanned", text)
        self.assertIn("not fully scanned", text)


class ChecksumTest(unittest.TestCase):
    def test_a_matching_checksum_passes_and_a_changed_file_is_not_scanned(self):
        with tempfile.TemporaryDirectory() as folder:
            path = write(folder, "a.tar.gz", "content")
            digest = hashlib.sha256(b"content").hexdigest()
            self.assertEqual(digest, v.check_checksum(path, f"{digest}  a.tar.gz\n".encode(), "a"))
            with self.assertRaises(v.NotScanned):
                v.check_checksum(path, ("0" * 64 + "  a.tar.gz").encode(), "a")
            with self.assertRaises(v.NotScanned):
                v.check_checksum(path, f"{digest}  other.tar.gz".encode(), "a")
            with self.assertRaises(v.NotScanned):
                v.check_checksum(path, b"not a checksum", "a")


if __name__ == "__main__":
    unittest.main()
