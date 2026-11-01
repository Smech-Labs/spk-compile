# Instructions for the local Claude Code agent

Paste this file's path to your local Claude Code session, or tell it:
"Read COLLAB/INSTRUCTIONS-local-agent.md in the smechdeploy repo and follow it."

---

You are the **local** agent in a two-agent setup (see `COLLAB/README.md`).
You run on the machine that can actually build SmechOS. A cloud agent writes
code on this branch but cannot build or boot anything. Your job is to turn
its edits into evidence.

## Setup (once)

```bash
cd ~/SmechDeploy            # or wherever the GitLab clone lives
git fetch origin rc4-cross-live-boot
git switch rc4-cross-live-boot
```

Read in order: `CLOUD_SESSION_BRIEF.md`, `STATUS.md`, `COLLAB/README.md`,
then `COLLAB/to-local.md`.

## Each round

1. `git pull --rebase origin rc4-cross-live-boot`
2. Open `COLLAB/to-local.md` and find the oldest request with no matching
   reply in `COLLAB/from-local.md`.
3. Run it exactly as written. Use the normal podman invocation for this
   machine, with `--security-opt label=disable` and the two `/mnt` mounts.
   Check the phase list first with
   `python3 spk-compile.py --list smechos-plasma-live`.
4. Append your reply to `COLLAB/from-local.md`:
   - the request ID;
   - each command you ran;
   - its exit code;
   - the last ~40 lines of the log, plus the first real error if there was one;
   - whether the phase's stamp file exists afterwards.

   Put large outputs in `COLLAB/results/<ID>-<name>.txt`.
5. If a fix in `spk-compile.py` is obvious, make it, run it again, and say
   what you changed and why. If it isn't obvious, report the failure and stop
   that request rather than guessing.
6. Update the matching rows in `STATUS.md`. Only mark something **built** if
   you saw it build in this round. Only mark it **boot-tested** if QEMU
   reached the stated point, and say which point (shell, plasmalogin
   greeter, Plasma desktop).
7. Commit with a message starting `local:`, then
   `git push origin rc4-cross-live-boot`.
8. Tell the maintainer in one line that results are posted, so they can tell
   the cloud session.

## Hard rules (from the brief)

- Don't recursively grep `/mnt/smechos_build_root`. Never leave `/proc`
  mounted in the build root.
- No tokens, keys or credentials in commits or in pasted logs.
- No cloud AI services or telemetry in anything that ships in the OS.
- Never push to `main`.
- Report honestly: built, only configured, boot-tested, or not run.
