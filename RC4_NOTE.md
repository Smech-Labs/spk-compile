# SmechOS RC4: how it was made

RC4 ships 2026-11-30 (feature freeze was 2026-11-09). Only fixes to existing
supply and upstream bugfix versions go in; no new KDE Plasma minor and no new
kernel series.

SmechOS was an idea by **Smech**, and Smech wrote and owns the project.

The work was done with AI assistance, credited as recorded in the git history
(counts as of 2026-11-16):

- **Gemini** (Google): named in the commit message "Add SmechOS briefing doc for
  manual Gemini relay" (cc40722, 2026-10-09). It is the only commit message
  that mentions Gemini.
- **Claude Sonnet 4.6** (Anthropic): 32 commits, 2026-07-02 to 2026-07-04.
- **Claude Sonnet 5**: 37 commits, 2026-07-31 to 2026-10-20.
- **Claude Opus 5**: 5 commits, 2026-08-06.
- **Claude Sonnet 5.5**: 111 commits, 2026-10-25 to 2026-11-14.
- **Claude Opus 5.5**: 93 commits, 2026-11-01 to 2026-11-14.

## Claude Code sessions recorded in commit trailers

| # | Session | Model: commits (dates) |
|---|---|---|
| 1 | https://claude.ai/code/session_01FuHgVzguYXCcPG7d7U8qxH | Sonnet 4.6: 32 (2026-07-02 to 07-04) |
| 2 | https://claude.ai/code/session_018dciA7CCQJJSFSBn3VmoRV | Sonnet 5: 1 (2026-07-31) |
| 3 | https://claude.ai/code/session_01DRvQutZdJrtoMF9ZErYo3a | Opus 5: 5 (2026-08-06); Sonnet 5: 7 (2026-09-13 to 09-14) |
| 4 | https://claude.ai/code/session_01GEVAv2hBoMeUX7i1qzQCm4 | Sonnet 5: 17 (2026-10-09 to 10-20); Sonnet 5.5: 4 (2026-10-25 to 10-27) |
| 5 | https://claude.ai/code/session_01Vk6snSUYBM5D5Bm1haf8Qy | Sonnet 5.5: 19 (2026-10-30 to 11-10) |
| 6 | https://claude.ai/code/session_01Vk6snQSz6zBb9zMSe3FyHM | Opus 5.5: 92 and Sonnet 5.5: 84 (2026-11-01 to 11-02) |
| 7 | https://claude.ai/code/session_01Vk6snT3jx7D5msx1NPrv5b | Sonnet 5.5: 4 (2026-11-13 to 11-14) |

A commit with two `Co-Authored-By` lines counts once per model. 13 further
commits carry a Claude trailer but no session link (12 Sonnet 5, 2026-09-12 to
2026-10-06, and 1 Opus 5.5, 2026-11-14), so their sessions cannot be listed.
Counts will be re-run at release time.

## What this means

AI-written code in RC4 is prototype scaffolding. From 2026-11-30 to 2027-10-21
the project follows `NO_VIBE_CODING.md`: it is reviewed and replaced by
engineered code, with a documented exception for the project owner's own
development.
