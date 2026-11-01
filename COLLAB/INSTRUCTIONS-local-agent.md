# Instructions for the local Claude Code agent

Paste this file's path to your local Claude Code session, or tell it:
"Read COLLAB/INSTRUCTIONS-local-agent.md in the smechdeploy repo and follow it."

---

You are the **local** agent in a two-agent setup (see `COLLAB/README.md`).
You run on the machine that can actually build SmechOS. A cloud agent writes
code on this branch but cannot build or boot anything. Your job is to turn
its edits into evidence.

## Setup (once)

Either work over the SSH relay, directly in the cloud container's
`/home/user/smechdeploy` (read and write files there; build on *your*
machine), or import the cloud agent's commits into your own clone:

```bash
cd ~/SmechDeploy
git fetch /path/to/rc4-cross-live-boot.bundle rc4-cross-live-boot:rc4-cross-live-boot
git switch rc4-cross-live-boot
```

(`out/rc4-cross-live-boot.bundle` is in the cloud working dir; the maintainer
downloads it from the Claude app. `git am out/patches/*.patch` on a branch
made from `main` works too.)

Read in order: `CLOUD_SESSION_BRIEF.md`, `STATUS.md`, `COLLAB/README.md`,
then `COLLAB/to-local.md`.

## Each round

1. Get the latest files (SSH relay: they are live; otherwise a fresh bundle).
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
7. Commit with a message starting `local:`. Don't push to GitLab (the
   maintainer's instruction). Over SSH, commit in the cloud container's
   checkout; otherwise hand `from-local.md` and your patches to the maintainer.
8. Tell the maintainer in one line that results are posted, so they can tell
   the cloud session.

## Hard rules (from the brief)

- Don't recursively grep `/mnt/smechos_build_root`. Never leave `/proc`
  mounted in the build root.
- No tokens, keys or credentials in commits or in pasted logs.
- No cloud AI services or telemetry in anything that ships in the OS.
- Never push to `main`.
- Report honestly: built, only configured, boot-tested, or not run.
