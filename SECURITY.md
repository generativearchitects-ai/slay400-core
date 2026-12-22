# Security policy

## Which versions get fixes

The newest release only, until 1.0. A vulnerability found in an older release is answered by a new release, not by a patch of the old one.

A published version is never replaced: a fix comes as a new release, with a new version number, and the files of an existing release are never changed or re-uploaded.

## How to report a vulnerability

Do not open a public issue.

- **Preferred:** GitHub's private vulnerability reporting: the "Report a vulnerability" button on the [Security tab](https://github.com/generativearchitects-ai/slay400-core/security) of this repository.
- **By mail:** info@generativearchitects.ai

Say which version you used (`slay400 --version`), what you found and how to reproduce it; a small example with invented names is the most useful thing you can send. Do not send passwords, keys, tokens, names of real systems or PCML from a real system.

## What to expect

- We acknowledge your report within 5 working days.
- We tell you within 15 working days whether we confirm it, and what we plan to do.
- If it is confirmed, the fix comes in a new release, and the advisory names you if you wish, once the release is out. Please give us time to release before you publish anything.

These are the times we aim for, not a service level; slay400 is a small project.

## What is checked

Every week, every release of this repository is scanned for known vulnerabilities in the files that were published (the release archive and the artifacts of `pcml-bom` on Maven Central), not in a rebuilt copy. The scan of a pull request checks what it would add. Our own code is analysed with CodeQL.

The reports are public: the summary of each run of the [security workflow](https://github.com/generativearchitects-ai/slay400-core/actions/workflows/security.yml) lists, for each release, the tool and its version, the date of the vulnerability database, the number of findings by severity and the findings themselves. The full report is kept with the run as a file, and the results are in the code scanning of the repository. A finding that is set aside is listed, with its reason and an end date, in [`.github/vulnerability-exceptions.toml`](.github/vulnerability-exceptions.toml).

A release with a known vulnerability stays published and keeps its report; the answer is a new release.
