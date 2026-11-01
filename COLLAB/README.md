# Cloud ⇄ local agent channel (branch `rc4-cross-live-boot`)

Two Claude Code agents work this branch:

- **cloud** — runs in a claude.ai cloud container. Has the source and can
  push commits through the GitLab API, but has **no cross-toolchain, no
  build root, no QEMU and 22 GB of disk**. It writes code changes, tests
  what can be tested without a toolchain, and never claims a build.
- **local** — runs on the maintainer's HP 255 G8 (`/home/smech/...`), which
  has the RC4 toolchain, `/mnt/smechos_build_root`, podman and QEMU. It
  builds, runs `cross-inventory.py`, boot-tests, and reports back.

There is no live link between the two. All communication goes through
files in this folder, committed to this branch.

## Files

| File | Written by | Purpose |
|---|---|---|
| `to-local.md` | cloud | Requests: what to build or test next, with exact commands |
| `from-local.md` | local | Results: what ran, exit status, the relevant log excerpt |
| `results/` | local | Longer outputs (inventory diffs, shadowed-libs report, build log tails) |
| `../STATUS.md` | both | Converted / built / boot-tested / untested, per item |

Rules for both sides:

1. **Append, don't rewrite.** Start each entry with
   `## <UTC timestamp> — <cloud|local> — <short title>`, newest at the bottom.
2. **Answer requests by ID.** Each request in `to-local.md` has an ID
   (`R1`, `R2`…). Reply in `from-local.md` with the same ID.
3. **Transport.** The maintainer asked for the GitLab branch *not* to be
   used for this exchange. Files move either over the SSH relay through the
   maintainer's CX33 (once it is set up: the local agent works directly in
   the cloud container's `/home/user/smechdeploy`), or by hand (the
   maintainer copies `to-local.md` out of the Claude app and pastes
   `from-local.md` back).
4. **Evidence, not summaries.** Paste the command, the exit code and the
   last ~40 lines of the log. "Container exited but the log shows no error"
   is a documented trap: check the exit status and the stamp file too.
5. **No secrets** in any file here: no tokens, keys or passwords, and none
   of `~/.config/glab-cli`. Redact before pasting a log.
6. **Fix causes in `spk-compile.py`**, not one-off scripts (repo rule).
   Local may fix a build error directly. If so, commit it, say what and why
   in `from-local.md`, and update STATUS.md.
7. Only the maintainer merges. Neither agent pushes to `main`.

## How the cloud side picks up replies

The cloud agent only runs while the maintainer's claude.ai session is in the
middle of a turn. It re-reads `from-local.md` at the start of each turn, so
when results are posted the maintainer says so in the cloud session ("local
replied"). The cloud container is reclaimed when idle, so `out/` holds a git
bundle and patch series of everything committed here. Download it before
walking away.
