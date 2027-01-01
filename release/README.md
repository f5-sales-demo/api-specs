# Release artifacts

Run **Validate and Release** on GitHub with the default `preview` option to validate
and build an OpenAPI 3.2.1 candidate. Clear `preview` on `main` to publish an immutable
prerelease after the two candidate builds agree.

The release ZIP contains these files.

- `domains/` holds the individual OpenAPI 3.2.1 specifications with their source filenames.
- `openapi.json` and `openapi.yaml` provide equivalent aggregates.
- `CHANGELOG.md` records reconciliation and upstream changes by file.
- `VALIDATION_REPORT.md` records the offline validation summary.
- `QUALITY_REPORT.json` records structural validation, Spectral and spelling findings,
  operation counts, and the reviewed duplicate route selections.
- `manifest.json` records source provenance and the SHA-256 of each packaged file.

The prerelease also includes the exact `CHANGELOG.md` bytes and `upstream-index.zip`.
The next run verifies all three assets before using that index as its comparison baseline.
The checked-in `specs/` and `upstream/` directories retain the preceding stable snapshot.
