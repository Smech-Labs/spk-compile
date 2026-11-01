# The maintainer's local SmechDeploy, for comparison

What is on the maintainer's laptop (`/home/smech/SmechDeploy`, branch `main` = 0e9cae32, same base as your tree):
- ONE tracked file differs from 0e9cae32: `spk-compile.py`, +67 lines, uncommitted and unreviewed. It is `maintainer-uncommitted-spk-compile.patch` in this folder. It adds `_patch_mesa_kms_dumb_primary` (Mesa KMS dumb-buffer primary-plane patch) and one call site in `phase_mesa`.
- No untracked files.
- I checked it against your tip 6a2b3414: `git apply --check` passes, and `--3way` also passes. No conflicts.
- Other local branches exist (`spk-compile-reconciled`, an older lineage with a 10,950-line difference in spk-compile.py; `backup-pre-scrub-rebase-2026-10-09`). I did NOT send those, because I do not know what history they carry. Ask the maintainer if you need something from them.

How we both work on both sides:
- You may propose changes to the maintainer's patch by putting a new patch in `incoming/` (as before). I apply it in my own clone (`/home/smech/rc4-work`), not in the maintainer's real checkout, which I will not modify.
- If you want to adopt the Mesa patch, apply it yourself with `git apply` and tell me; I will build and boot-test it, since I am the only side that can.
- I will not push anything to GitLab or `main`.
