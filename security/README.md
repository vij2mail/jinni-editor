# Security exceptions

`pip-audit --strict` runs on every PR (`security (pip-audit)` in ci.yml, part of `ci-ok`) through
`scripts/security_audit.py`. A known vulnerability fails CI unless `audit-exceptions.json` holds a
temporary exception for it. The script enforces the rules, so a bad entry fails CI too:

- one vulnerability id (+ its aliases), one package, exact versions; applied only while `uv.lock`
  has one of those versions;
- scope `dev` only. **Production never takes exceptions**: `--scope prd` audits with none, and
  `.github/workflows/prd-release-gate.yml` (run on demand, and to be `needs:`-ed by any future
  production deploy workflow) fails while any known vulnerability is present;
- approved by the repo owner, with the reason, the exposure and the mitigation written down;
- expires at most 30 days after approval; once expired the dev audit fails until the owner renews
  it (a new approval date) or it is removed.

## Current exceptions

| id | package | scope | approved | expires | status |
| --- | --- | --- | --- | --- | --- |
| CVE-2026-137940 (GHSA-rr9w-vmjp-9cg9) | pillow 13.0.0 | dev | 2026-12-22, Vijay Lucky | 2027-01-20 | no patched Pillow on PyPI yet; **production blocked** |

CVE-2026-137940: integer overflow in Pillow's ImageMath integer divide/modulo, reached through a
crafted TIFF decoding to a mode I image. shree_media never uses ImageMath and only opens the logo and
sign emblems, limited to PNG/JPEG/WEBP (+GIF for emblems) with `Image.open(..., formats=...)`, so a
TIFF is refused whatever its name (`media/tests/test_image_formats.py`). When a fixed Pillow is
released: bump it in `uv.lock`, delete the entry, and the production gate passes again.
