#!/usr/bin/env python3
"""Vulnerability scans of what slay400-core has released (kickoff 24, decision 177).

What is scanned is what users have: the published release archive and the published artifacts of pcml-bom, fetched
as they are, checked against the checksums published with them, never a rebuilt tag. Python 3.11 or later, standard
library only (tomllib for the exceptions file).

Subcommands:

  releases         the weekly scan: every release (not a draft) of the repository, rule 3 decides the exit code.
  scan-dir         one scan of one folder, JSON written to a file (the pull request check uses it twice).
  pr-check         compares two scans (the pull request and main): a high or critical finding with a fix that main
                   does not already have fails.
  check-exceptions validates the exceptions file; an exception without a reason or a date fails.

Exit codes: 0 fine; 1 the rule of the subcommand failed (a finding, an invalid exception); 2 the tool itself failed
(Grype could not run, the database could not be fetched, the GitHub API refused): never mistaken for a finding, and
never green.

What the tools print is data, not instructions: only the fields read below are used, every value that reaches a
report is cut down to a safe character set, and nothing a tool prints is ever echoed as a workflow command.
No token is read except GH_TOKEN / GITHUB_TOKEN, the one of the run, and only to list the releases of this repository.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

# The product's names, once (CLAUDE.md: the name stays cheap to change).
PRODUCT = "slay400"
MAVEN_GROUP_PATH = "ai/generativearchitects/slay400"
BOM_ARTIFACT = "pcml-bom"
CENTRAL = os.environ.get("SLAY400_CENTRAL", "https://repo1.maven.org/maven2")
API = os.environ.get("SLAY400_GITHUB_API", "https://api.github.com")

SEVERITIES = ("Critical", "High", "Medium", "Low", "Negligible", "Unknown")
# Rule 3 and rule 4: these severities, with a fix, are what turns the badge red.
BLOCKING_SEVERITIES = frozenset({"Critical", "High"})

USER_AGENT = "slay400-vulnerability-scan"


class ToolError(Exception):
    """The tool or the network failed: exit code 2. args[0] is one line for a person; never a token."""


class NotScanned(Exception):
    """One artifact could not be fetched or did not match its checksum: reported as 'not scanned', exit code unaffected."""


# --------------------------------------------------------------------------------------------------------------------
# Findings

def safe(text: object, limit: int = 120) -> str:
    """A value from a tool or an artifact, cut down to characters that cannot change a Markdown table, a link or a
    workflow command."""
    cleaned = re.sub(r"[^A-Za-z0-9._:+@/() -]", "?", str(text))
    return cleaned[:limit]


@dataclass(frozen=True)
class Finding:
    id: str
    severity: str
    package: str
    version: str
    fix_state: str
    fix_versions: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()

    @property
    def fixable(self) -> bool:
        return self.fix_state == "fixed" and bool(self.fix_versions)

    @property
    def blocking(self) -> bool:
        return self.severity in BLOCKING_SEVERITIES and self.fixable

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.id.lower(), self.package.lower(), self.version)

    def names(self) -> set[str]:
        return {self.id.lower(), *(alias.lower() for alias in self.aliases)}


@dataclass(frozen=True)
class ScanInfo:
    tool: str = "grype"
    version: str = "unknown"
    database_built: str = "unknown"
    database_schema: str = "unknown"


def _severity(raw: object) -> str:
    text = str(raw or "").strip().capitalize()
    return text if text in SEVERITIES else "Unknown"


def parse_grype(document: dict) -> tuple[list[Finding], ScanInfo]:
    """The findings of a Grype JSON report, one per vulnerability and package version, and the tool's own identity."""
    found: dict[tuple[str, str, str], Finding] = {}
    for match in document.get("matches", []):
        vulnerability = match.get("vulnerability", {})
        artifact = match.get("artifact", {})
        fix = vulnerability.get("fix", {})
        aliases = tuple(
            safe(related.get("id", ""))
            for related in match.get("relatedVulnerabilities", []) or []
            if related.get("id")
        )
        finding = Finding(
            id=safe(vulnerability.get("id", "unknown")),
            severity=_severity(vulnerability.get("severity")),
            package=safe(artifact.get("name", "unknown")),
            version=safe(artifact.get("version", "unknown")),
            fix_state=safe(fix.get("state", "unknown")),
            fix_versions=tuple(safe(v) for v in (fix.get("versions") or [])),
            aliases=aliases,
        )
        found.setdefault(finding.key, finding)
    descriptor = document.get("descriptor", {})
    status = (descriptor.get("db") or {}).get("status") or {}
    info = ScanInfo(
        tool=safe(descriptor.get("name", "grype")),
        version=safe(descriptor.get("version", "unknown")),
        database_built=safe(status.get("built", "unknown")),
        database_schema=safe(status.get("schemaVersion", "unknown")),
    )
    ordered = sorted(found.values(), key=lambda f: (SEVERITIES.index(f.severity), f.package, f.id))
    return ordered, info


def count_by_severity(findings: list[Finding]) -> dict[str, int]:
    counts = {severity: 0 for severity in SEVERITIES}
    for finding in findings:
        counts[finding.severity] += 1
    return counts


# --------------------------------------------------------------------------------------------------------------------
# Exceptions (rule 5): in the open, with a reason and a date after which the finding counts again.

@dataclass(frozen=True)
class Exemption:
    id: str
    reason: str
    until: datetime.date

    def covers(self, finding: Finding) -> bool:
        return self.id.lower() in finding.names()

    def active(self, today: datetime.date) -> bool:
        return today <= self.until


_EXEMPTION_KEYS = {"id", "reason", "until"}
_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,80}$")


def load_exceptions(path: Path) -> tuple[list[Exemption], list[str]]:
    """The exceptions of the file and the problems found in it. A missing file is a problem: the rule is always visible."""
    try:
        import tomllib
    except ModuleNotFoundError:  # Python before 3.11
        return [], [f"{path}: Python 3.11 or later is needed to read the exceptions file"]
    if not path.is_file():
        return [], [f"{path}: the exceptions file does not exist (an empty file with only comments is fine)"]
    try:
        document = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        return [], [f"{path}: not valid TOML: {safe(error, 200)}"]
    problems: list[str] = []
    exemptions: list[Exemption] = []
    for key in document:
        if key != "exception":
            problems.append(f"{path}: unknown top-level key '{safe(key)}' (only [[exception]] tables are read)")
    entries = document.get("exception", [])
    if not isinstance(entries, list):
        return [], [f"{path}: 'exception' must be a list of [[exception]] tables"]
    for number, entry in enumerate(entries, start=1):
        where = f"{path}: exception {number}"
        if not isinstance(entry, dict):
            problems.append(f"{where}: not a table")
            continue
        for key in entry:
            if key not in _EXEMPTION_KEYS:
                problems.append(f"{where}: unknown key '{safe(key)}'")
        ident = entry.get("id")
        reason = entry.get("reason")
        until = entry.get("until")
        ok = True
        if not isinstance(ident, str) or not _ID_PATTERN.match(ident.strip()):
            problems.append(f"{where}: 'id' is missing or is not a vulnerability identifier (CVE-..., GHSA-...)")
            ok = False
        if not isinstance(reason, str) or len(reason.split()) < 3:
            problems.append(f"{where} ({safe(ident)}): 'reason' is missing or empty; say why the finding does not apply")
            ok = False
        if isinstance(until, datetime.datetime) or not isinstance(until, datetime.date):
            problems.append(f"{where} ({safe(ident)}): 'until' is missing or is not a date (until = 2027-03-31)")
            ok = False
        if ok:
            exemptions.append(Exemption(ident.strip(), reason.strip(), until))
    return exemptions, problems


@dataclass
class Assessment:
    """The findings of one scan after the exceptions: what counts, what is set aside, what an expired exception returned."""
    counted: list[Finding] = field(default_factory=list)
    set_aside: list[tuple[Finding, Exemption]] = field(default_factory=list)
    returned: list[tuple[Finding, Exemption]] = field(default_factory=list)

    @property
    def blocking(self) -> list[Finding]:
        return [finding for finding in self.counted if finding.blocking]


def assess(findings: list[Finding], exemptions: list[Exemption], today: datetime.date) -> Assessment:
    result = Assessment()
    for finding in findings:
        covering = [e for e in exemptions if e.covers(finding)]
        active = [e for e in covering if e.active(today)]
        if active:
            result.set_aside.append((finding, active[0]))
            continue
        if covering:
            result.returned.append((finding, covering[0]))
        result.counted.append(finding)
    return result


# --------------------------------------------------------------------------------------------------------------------
# Fetching what was published

def _request(url: str, token: str | None = None) -> urllib.request.Request:
    headers = {"User-Agent": USER_AGENT}
    if token:
        headers["Authorization"] = f"Bearer {token}"
        headers["Accept"] = "application/vnd.github+json"
    return urllib.request.Request(url, headers=headers)


def _get(url: str, token: str | None = None, attempts: int = 3) -> bytes:
    last: Exception | None = None
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(_request(url, token), timeout=120) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if error.code in (404, 410):
                raise
            last = error
        except urllib.error.URLError as error:
            last = error
        time.sleep(2 * (attempt + 1))
    raise ToolError(f"could not fetch {safe(url, 200)}: {safe(last, 200)}")


def list_releases(repo: str, token: str | None) -> list[dict]:
    """Every release of the repository that is not a draft, newest first."""
    releases: list[dict] = []
    page = 1
    while True:
        url = f"{API}/repos/{repo}/releases?per_page=100&page={page}"
        try:
            batch = json.loads(_get(url, token))
        except urllib.error.HTTPError as error:
            raise ToolError(f"the releases of {repo} could not be listed (HTTP {error.code})") from error
        if not batch:
            break
        releases.extend(batch)
        page += 1
    published = [r for r in releases if not r.get("draft")]
    published.sort(key=lambda r: r.get("published_at") or r.get("created_at") or "", reverse=True)
    return published


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def check_checksum(path: Path, published: bytes, label: str) -> str:
    """The published checksum is 'HASH  name' or just 'HASH'. Returns the hash; raises NotScanned if the file differs."""
    text = published.decode("utf-8", "replace").strip()
    match = re.match(r"^([0-9a-fA-F]{64})(?:\s+\*?(\S+))?$", text.splitlines()[0] if text else "")
    if not match:
        raise NotScanned(f"the published checksum of {label} is not a SHA-256 value")
    if match.group(2) and match.group(2) != path.name:
        raise NotScanned(f"the published checksum of {label} names a different file")
    actual = sha256_of(path)
    if actual != match.group(1).lower():
        raise NotScanned(f"the checksum of {label} does not match the one published with it")
    return actual


def fetch_archive(release: dict, version: str, folder: Path) -> tuple[Path, str]:
    """The release archive from the GitHub Release, checked against the .sha256 published beside it, unpacked."""
    name = f"{PRODUCT}-{version}.tar.gz"
    assets = {a["name"]: a["browser_download_url"] for a in release.get("assets", [])}
    if name not in assets:
        raise NotScanned(f"the release has no asset {name}")
    if name + ".sha256" not in assets:
        raise NotScanned(f"the release has no checksum {name}.sha256, so the archive cannot be checked")
    archive = folder / name
    try:
        archive.write_bytes(_get(assets[name]))
        published = _get(assets[name + ".sha256"])
    except urllib.error.HTTPError as error:
        raise NotScanned(f"{name} could not be downloaded (HTTP {error.code})") from error
    digest = check_checksum(archive, published, name)
    target = folder / "unpacked"
    target.mkdir()
    try:
        with tarfile.open(archive) as bundle:
            bundle.extractall(target, filter="data")  # refuses links and paths outside the folder
    except (tarfile.TarError, OSError) as error:
        raise NotScanned(f"{name} could not be unpacked: {safe(error, 200)}") from error
    return target, digest


def fetch_bom(version: str, folder: Path) -> tuple[Path, str]:
    """The published artifacts of pcml-bom at this version, from Maven Central, checked against the SHA-256 beside them."""
    base = f"{CENTRAL}/{MAVEN_GROUP_PATH}/{BOM_ARTIFACT}/{version}"
    pom = folder / f"{BOM_ARTIFACT}-{version}.pom"
    try:
        pom.write_bytes(_get(f"{base}/{pom.name}"))
        published = _get(f"{base}/{pom.name}.sha256")
    except urllib.error.HTTPError as error:
        if error.code in (404, 410):
            raise NotScanned(f"{BOM_ARTIFACT} {version} is not on Maven Central (HTTP {error.code})") from error
        raise NotScanned(f"{BOM_ARTIFACT} {version} could not be fetched (HTTP {error.code})") from error
    digest = check_checksum(pom, published, pom.name)
    return folder, digest


def java_components(folder: Path) -> list[str]:
    """group:artifact:version of every Maven component the jars below the folder say they contain (pom.properties), read
    here independently of the scanner, so that a scan that saw nothing is never mistaken for a clean one."""
    found: set[str] = set()
    for jar in sorted(folder.rglob("*.jar")):
        try:
            with zipfile.ZipFile(jar) as archive:
                for entry in archive.namelist():
                    if entry.startswith("META-INF/maven/") and entry.endswith("/pom.properties"):
                        properties = dict(
                            line.split("=", 1) for line in archive.read(entry).decode("utf-8", "replace").splitlines()
                            if "=" in line and not line.startswith("#")
                        )
                        found.add(":".join(safe(properties.get(k, "?")) for k in ("groupId", "artifactId", "version")))
        except (zipfile.BadZipFile, OSError):
            continue
    return sorted(found)


# --------------------------------------------------------------------------------------------------------------------
# Running Grype

def grype_environment() -> dict[str, str]:
    environment = dict(os.environ)
    # Nothing leaves the machine but the download of the public database; no check for a newer Grype.
    environment["GRYPE_CHECK_FOR_APP_UPDATE"] = "false"
    return environment


def update_database(grype: str) -> None:
    """One download of the vulnerability database per run, so every scan of the run uses the same one."""
    last = ""
    for attempt in range(3):
        result = subprocess.run([grype, "db", "update"], capture_output=True, text=True, env=grype_environment())
        if result.returncode == 0:
            return
        last = (result.stderr or result.stdout).strip().splitlines()[-1:] or ["no output"]
        last = last[0]
        time.sleep(5 * (attempt + 1))
    raise ToolError(f"the vulnerability database could not be updated: {safe(last, 200)}")


def run_grype(grype: str, folder: Path, json_path: Path, sarif_path: Path | None = None) -> dict:
    json_path.parent.mkdir(parents=True, exist_ok=True)
    command = [grype, f"dir:{folder}", "-o", f"json={json_path}"]
    if sarif_path is not None:
        sarif_path.parent.mkdir(parents=True, exist_ok=True)
        command += ["-o", f"sarif={sarif_path}"]
    environment = grype_environment()
    environment["GRYPE_DB_AUTO_UPDATE"] = "false"
    result = subprocess.run(command, capture_output=True, text=True, env=environment)
    if result.returncode != 0:
        tail = (result.stderr or "").strip().splitlines()[-1:] or ["no output"]
        raise ToolError(f"grype failed on {safe(folder.name)} (exit {result.returncode}): {safe(tail[0], 200)}")
    try:
        return json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ToolError(f"grype wrote no readable report for {safe(folder.name)}: {safe(error, 200)}") from error


def canary(grype: str) -> None:
    """A scan that finds nothing is only worth something if the scanner can find something: a jar that holds nothing but
    the metadata of a component with a famous vulnerability (Log4Shell, CVE-2021-44228, in log4j-core 2.14.1) must be
    reported as a Critical finding with a fix, before any release is scanned. Otherwise the run fails (exit code 2), so that
    an empty database or a broken scanner is never a green badge."""
    with tempfile.TemporaryDirectory(prefix="slay400-canary-") as temporary:
        folder = Path(temporary)
        with zipfile.ZipFile(folder / "canary.jar", "w") as jar:
            jar.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")  # without it the scanner does not read the jar
            jar.writestr("META-INF/maven/org.apache.logging.log4j/log4j-core/pom.properties",
                         "groupId=org.apache.logging.log4j\nartifactId=log4j-core\nversion=2.14.1\n")
        document = run_grype(grype, folder, folder / "canary.json")
    findings, _ = parse_grype(document)
    if not any(f.id == "CVE-2021-44228" or "CVE-2021-44228" in f.aliases for f in findings if f.blocking):
        raise ToolError("the canary failed: Grype did not report CVE-2021-44228 (Critical, with a fix) for log4j-core 2.14.1, "
                        "so no result of this run can be trusted")


# --------------------------------------------------------------------------------------------------------------------
# The weekly scan of every release

@dataclass
class TargetResult:
    name: str  # "archive" or "pcml-bom"
    label: str
    scanned: bool = False
    reason: str = ""
    sha256: str = ""
    components: list[str] = field(default_factory=list)
    assessment: Assessment = field(default_factory=Assessment)
    raw_json: str = ""
    sarif: str = ""


@dataclass
class ReleaseResult:
    tag: str
    version: str
    published_at: str
    prerelease: bool
    newest: bool = False
    targets: list[TargetResult] = field(default_factory=list)

    def counted(self) -> list[Finding]:
        return [f for t in self.targets if t.scanned for f in t.assessment.counted]

    def blocking(self) -> list[Finding]:
        return [f for t in self.targets if t.scanned for f in t.assessment.blocking]


def scan_release(release: dict, grype: str, out: Path, exemptions: list[Exemption], today: datetime.date,
                 info_sink: list[ScanInfo]) -> ReleaseResult:
    tag = release["tag_name"]
    version = tag[1:] if tag.startswith("v") else tag
    result = ReleaseResult(tag=safe(tag), version=safe(version), published_at=safe(release.get("published_at", "")),
                           prerelease=bool(release.get("prerelease")))
    for name, fetch in (("archive", fetch_archive), (BOM_ARTIFACT, None)):
        label = f"{PRODUCT}-{version}.tar.gz" if name == "archive" else f"{BOM_ARTIFACT} {version} (Maven Central)"
        target = TargetResult(name=name, label=label)
        result.targets.append(target)
        with tempfile.TemporaryDirectory(prefix="slay400-scan-") as temporary:
            folder = Path(temporary)
            try:
                if name == "archive":
                    scan_folder, target.sha256 = fetch_archive(release, version, folder)
                else:
                    scan_folder, target.sha256 = fetch_bom(version, folder)
            except NotScanned as reason:
                target.reason = str(reason)
                continue
            target.components = java_components(scan_folder)
            if name == "archive" and not target.components:
                raise ToolError(f"{label} holds no Java component that could be recognised: the scan would say nothing")
            stem = f"{safe(tag)}-{name}"
            json_path = out / "grype" / f"{stem}.json"
            sarif_path = out / "sarif" / f"{stem}.sarif"
            document = run_grype(grype, scan_folder, json_path, sarif_path)
            findings, info = parse_grype(document)
            info_sink.append(info)
            target.assessment = assess(findings, exemptions, today)
            target.scanned = True
            target.raw_json = str(json_path.relative_to(out))
            target.sarif = str(sarif_path.relative_to(out))
    return result


def verdict(results: list[ReleaseResult]) -> list[str]:
    """Rule 3: the reasons the run is red; empty when it is not. Only the newest release counts."""
    if not results:
        return []
    newest = results[0]
    return [
        f"{finding.id} ({finding.severity}) in {finding.package} {finding.version}, fixed in "
        f"{', '.join(finding.fix_versions)}, in the newest release {newest.tag}"
        for finding in newest.blocking()
    ]


def render_markdown(results: list[ReleaseResult], info: ScanInfo | None, reasons: list[str], repo: str,
                    generated: str, exemption_count: int) -> str:
    lines = ["# Vulnerability scan of the releases of " + safe(repo), ""]
    lines.append(f"Generated {generated}. Tool: {info.tool} {info.version}; vulnerability database built "
                 f"{info.database_built} (schema {info.database_schema})." if info else
                 f"Generated {generated}. No release was scanned, so no tool ran.")
    lines += ["", "What is scanned is what was published: the release archive from the GitHub Release and the artifacts of "
              f"{BOM_ARTIFACT} from Maven Central, each checked against the checksum published with it. A finding counts "
              "(turns the run red) only in the newest release, only at severity High or Critical, and only when a fixed "
              "version of the component exists.", ""]
    if reasons:
        lines += ["## Result: RED", ""] + [f"- {reason}" for reason in reasons] + [""]
    else:
        lines += ["## Result: green", ""]
        if results and not results[0].blocking():
            lines += [f"The newest release, {results[0].tag}, has no High or Critical finding with a fix.", ""]
    if results and any(not t.scanned for t in results[0].targets):
        lines += ["**The newest release was not fully scanned** (see the table); the colour says nothing about the part "
                  "that was not scanned.", ""]
    lines += ["## Releases", "", "| Release | Published | Artifact | Scanned | " + " | ".join(SEVERITIES) + " | Components |",
              "|---|---|---|---|" + "---|" * len(SEVERITIES) + "---|"]
    for release in results:
        newest = " (newest)" if release.newest else ""
        for target in release.targets:
            if target.scanned:
                counts = count_by_severity(target.assessment.counted)
                cells = " | ".join(str(counts[s]) for s in SEVERITIES)
                lines.append(f"| {release.tag}{newest} | {release.published_at[:10]} | {safe(target.label)} | yes | {cells} | "
                             f"{len(target.components) or 'pom only'} |")
            else:
                lines.append(f"| {release.tag}{newest} | {release.published_at[:10]} | {safe(target.label)} | **not scanned**: "
                             f"{safe(target.reason, 200)} |" + " |" * (len(SEVERITIES) + 1))
    lines.append("")
    for release in results:
        for target in release.targets:
            if not target.scanned:
                continue
            if not (target.assessment.counted or target.assessment.set_aside):
                continue
            lines += [f"### {release.tag}, {safe(target.label)}", "", "| Identifier | Severity | Component | Version | Fixed in | Note |",
                      "|---|---|---|---|---|---|"]
            returned = {f.key for f, _ in target.assessment.returned}
            for finding in target.assessment.counted:
                note = "exception expired, counts again" if finding.key in returned else ""
                lines.append(f"| {finding.id} | {finding.severity} | {finding.package} | {finding.version} | "
                             f"{', '.join(finding.fix_versions) or 'no fix'} | {note} |")
            for finding, exemption in target.assessment.set_aside:
                lines.append(f"| {finding.id} | {finding.severity} | {finding.package} | {finding.version} | "
                             f"{', '.join(finding.fix_versions) or 'no fix'} | set aside until {exemption.until}: "
                             f"{safe(exemption.reason, 200)} |")
            lines.append("")
    lines += ["## Data used", ""]
    for release in results:
        for target in release.targets:
            if target.scanned:
                lines.append(f"- {release.tag}, {safe(target.label)}: SHA-256 {target.sha256}"
                             + (f", {len(target.components)} Maven components recognised" if target.components else ""))
    lines += ["", f"Exceptions in force in the file: {exemption_count}. A finding set aside is listed above, never hidden.", ""]
    return "\n".join(lines)


def report_dict(results: list[ReleaseResult], info: ScanInfo | None, reasons: list[str], repo: str, generated: str) -> dict:
    def finding_dict(finding: Finding) -> dict:
        return {"id": finding.id, "severity": finding.severity, "package": finding.package, "version": finding.version,
                "fixed_in": list(finding.fix_versions), "aliases": list(finding.aliases)}
    return {
        "repository": repo, "generated": generated, "red": bool(reasons), "reasons": reasons,
        "tool": {"name": info.tool, "version": info.version, "database_built": info.database_built,
                 "database_schema": info.database_schema} if info else None,
        "releases": [{
            "tag": r.tag, "published_at": r.published_at, "prerelease": r.prerelease, "newest": r.newest,
            "targets": [{
                "name": t.name, "label": t.label, "scanned": t.scanned, "reason": t.reason, "sha256": t.sha256,
                "components": t.components,
                "counts": count_by_severity(t.assessment.counted) if t.scanned else None,
                "findings": [finding_dict(f) for f in t.assessment.counted],
                "set_aside": [{**finding_dict(f), "until": str(e.until), "reason": e.reason} for f, e in t.assessment.set_aside],
                "grype_json": t.raw_json, "sarif": t.sarif,
            } for t in r.targets],
        } for r in results],
    }


def tag_commit(repo: str, tag: str, token: str | None) -> str | None:
    """The commit a tag points to (for the upload to code scanning), or None."""
    try:
        reference = json.loads(_get(f"{API}/repos/{repo}/git/ref/tags/{urllib.parse.quote(tag)}", token))
        obj = reference["object"]
        if obj["type"] == "tag":
            obj = json.loads(_get(f"{API}/repos/{repo}/git/tags/{obj['sha']}", token))["object"]
        return obj["sha"] if obj["type"] == "commit" else None
    except (urllib.error.HTTPError, ToolError, KeyError, ValueError):
        return None


def command_releases(args: argparse.Namespace) -> int:
    today = datetime.date.today()
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    exemptions, problems = load_exceptions(Path(args.exceptions))
    if problems:
        for problem in problems:
            print(f"::error::{problem}")
        return 1
    releases = list_releases(args.repo, token)
    if not releases:
        raise ToolError(f"{args.repo} has no release that is not a draft")
    newest_tag = releases[0]["tag_name"]
    if args.release:
        releases = [r for r in releases if r["tag_name"] == args.release]
        if not releases:
            raise ToolError(f"{args.repo} has no release with the tag {safe(args.release)}")
    update_database(args.grype)
    canary(args.grype)
    infos: list[ScanInfo] = []
    results = []
    for release in releases:
        result = scan_release(release, args.grype, out, exemptions, today, infos)
        result.newest = release["tag_name"] == newest_tag
        results.append(result)
    # With a single release chosen by hand, rule 3 applies to it only if it is the newest.
    reasons = verdict(results) if results[0].newest else []
    generated = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    info = infos[0] if infos else None
    markdown = render_markdown(results, info, reasons, args.repo, generated, len(exemptions))
    (out / "report.md").write_text(markdown, encoding="utf-8")
    (out / "report.json").write_text(json.dumps(report_dict(results, info, reasons, args.repo, generated), indent=2) + "\n",
                                     encoding="utf-8")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(markdown + "\n")
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        matrix = []
        for result in results:
            sha = tag_commit(args.repo, result.tag, token)
            for target in result.targets:
                if target.scanned and sha:
                    matrix.append({"tag": result.tag, "sha": sha, "sarif": target.sarif,
                                   "category": f"grype-{result.tag}-{target.name}"})
        with open(github_output, "a", encoding="utf-8") as handle:
            handle.write(f"matrix={json.dumps({'include': matrix})}\n")
    print(markdown)
    for reason in reasons:
        print(f"::error::{reason}")
    return 1 if reasons else 0


# --------------------------------------------------------------------------------------------------------------------
# The pull request check (rule 4)

def new_blocking(head: list[Finding], base: list[Finding], exemptions: list[Exemption], today: datetime.date) -> list[Finding]:
    """High or critical findings with a fix that the pull request brings and main does not already have."""
    already = {finding.key for finding in base}
    return [finding for finding in assess(head, exemptions, today).blocking if finding.key not in already]


def command_scan_dir(args: argparse.Namespace) -> int:
    folder = Path(args.dir)
    if not folder.is_dir():
        raise ToolError(f"{safe(args.dir)} is not a folder")
    if not java_components(folder):
        raise ToolError(f"{safe(args.dir)} holds no Java component that could be recognised: the scan would say nothing")
    if not args.no_update:
        update_database(args.grype)
    run_grype(args.grype, folder, Path(args.json))
    return 0


def command_pr_check(args: argparse.Namespace) -> int:
    exemptions, problems = load_exceptions(Path(args.exceptions))
    if problems:
        for problem in problems:
            print(f"::error::{problem}")
        return 1
    head, info = parse_grype(json.loads(Path(args.head).read_text(encoding="utf-8")))
    base, _ = parse_grype(json.loads(Path(args.base).read_text(encoding="utf-8")))
    today = datetime.date.today()
    blocking = new_blocking(head, base, exemptions, today)
    print(f"{info.tool} {info.version}, database built {info.database_built}")
    print(f"findings in the pull request: {len(head)}; already in main: {len(base)}; new with a High or Critical severity "
          f"and a fix: {len(blocking)}")
    for finding in blocking:
        message = (f"{finding.id} ({finding.severity}) in {finding.package} {finding.version}, fixed in "
                   f"{', '.join(finding.fix_versions)}: the pull request brings it and main does not have it")
        print(f"::error::{message}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("## Dependency check of the pull request\n\n"
                         f"{info.tool} {info.version}, database built {info.database_built}. "
                         f"New High or Critical findings with a fix: **{len(blocking)}**.\n\n")
    return 1 if blocking else 0


def command_check_exceptions(args: argparse.Namespace) -> int:
    exemptions, problems = load_exceptions(Path(args.file))
    for problem in problems:
        print(f"::error::{problem}")
    if not problems:
        print(f"{args.file}: {len(exemptions)} exception(s), each with an identifier, a reason and a date")
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    releases = sub.add_parser("releases", help="scan every release of a repository")
    releases.add_argument("--repo", required=True, help="OWNER/NAME")
    releases.add_argument("--grype", default="grype")
    releases.add_argument("--out", required=True, help="folder for the report and the raw results")
    releases.add_argument("--exceptions", required=True)
    releases.add_argument("--release", default="", help="scan this tag only")
    releases.set_defaults(run=command_releases)

    scan = sub.add_parser("scan-dir", help="scan one folder")
    scan.add_argument("--grype", default="grype")
    scan.add_argument("--dir", required=True)
    scan.add_argument("--json", required=True)
    scan.add_argument("--no-update", action="store_true", help="use the database already downloaded")
    scan.set_defaults(run=command_scan_dir)

    pull = sub.add_parser("pr-check", help="compare the scan of a pull request with the scan of main")
    pull.add_argument("--head", required=True)
    pull.add_argument("--base", required=True)
    pull.add_argument("--exceptions", required=True)
    pull.set_defaults(run=command_pr_check)

    check = sub.add_parser("check-exceptions", help="validate the exceptions file")
    check.add_argument("file")
    check.set_defaults(run=command_check_exceptions)

    args = parser.parse_args(argv)
    try:
        return args.run(args)
    except ToolError as error:
        print(f"::error::{error}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
