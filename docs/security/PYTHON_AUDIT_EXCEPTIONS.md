# Python audit exceptions

`pip-audit` blocks a release on any known vulnerability in `requirements.lock`
unless it is listed here and named by its exact ID in the `security-pip-audit`
gate of `certification/release_manifest.yaml`.

## CVE-2026-137940 (GHSA-rr9w-vmjp-9cg9), Pillow 13.0.0

Approved by the project owner on 28 December 2026.

- **Flaw:** a crafted TIFF processed with `ImageMath` can crash Pillow.
- **Why not upgrade:** 13.0.0 is the newest release and no fixed version exists.
- **Why it does not reach us:** Pillow is imported only by
  `signalrank_telegram/signal_charts.py`, which draws our own charts. SignalRank
  never opens image files with it and never uses `ImageMath`.
- **Controls:** only this ID is ignored, so any other finding still fails the
  gate. `tests/test_ci_security_gates_20261228.py` fails if our code starts using
  `ImageMath` or opening images, or if the locked Pillow version changes.
- **Remove when:** a Pillow release fixes the flaw. Upgrade the lock and delete
  this entry, the `--ignore-vuln` option and the test together.
