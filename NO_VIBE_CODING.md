# SmechOS No Vibe-Coding Policy

Status: in effect **2026-11-30 through 2027-10-21**. Owner: Smech.

## Why this exists

A meaningful amount of SmechOS through RC4 was written with AI assistance
(see `CREDITS.md` and `RC4_AI_PERSPECTIVE.md`). That work is prototype
scaffolding, not a finished, hand-reviewed form. This policy is the plan to
replace the scaffolding with deliberately engineered code that a human
understands.

"Vibe-coding" here means merging code that nobody has read and understood well
enough to explain and maintain.

## Rules during the policy period

1. **No unread code.** A change is not done until a human has read it and can
   explain what it does and why. "The agent said it works" is not a review.
2. **Replace the scaffolding.** Work through the AI-written code in this order:
   anything that runs with privileges, the installer, signing and key handling,
   the package manager (`spk`), boot and the build orchestrator
   (`spk-compile.py`), then everything else. Keep a list of what has been
   reviewed.
3. **Say what is tested.** Describe each change as built, configured or
   boot-tested, and don't claim more than was checked.
4. **Disclose AI help.** AI-assisted commits keep their `Co-Authored-By` and
   `Claude-Session` trailers (or the equivalent for the tool used). Gemini and
   other tools are named in the message.
5. **Outside contributors.** Contributions must say whether AI was used, and
   the author must be able to explain the change. Unreviewed AI-generated
   submissions are declined.
6. **Upstream stays upstream.** Vendored or compiled upstream code is not
   rewritten under this policy. The policy covers SmechOS's own code.

## Project-owner exception

The project owner (Smech) may use AI coding agents in developing SmechOS, so
that this policy does not block the owner's own development. The exception:

- covers the owner's own commits only, not outside contributors, vendored
  upstream code, or release signing and key handling;
- requires the disclosure in rule 4 on every AI-assisted commit;
- requires the owner's review (rule 1) before AI-written code counts as final,
  and line-by-line review for anything touching privileges, the installer or
  signing.

The exception is reviewed on **2027-10-21**, when the policy period ends.

## Change history

- 2026-11-16: first written down (draft by the owner with Claude Sonnet 5.5).
