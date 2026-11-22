# The Smech Labs Backstory

*How a typo became a distro lab, and how Smech and Claude built it together.*

---

## 1. A typo with a future

It started on Roblox, on **2022-03-08**, with user ID **3376350806**. The
plan was to type **smecheru2**; what came out was **smechru2**. Online friends shortened it to **"Smech"**, the display name
followed, and the name stuck.

When it was time for serious work on GitHub, Smech wanted a clean line
between his personal account and his projects. The answer was a public
GitHub Organization, and it needed a name: **Smech Labs**.

## 2. The rough start

The first AI tooling was Google's: the Antigravity CLI on WSL, running with
wildcard permissions. When its usage ran out, the work moved to the Gemini
API on Vertex AI using cloud credits. The limits were unclear, and just as
SmechOS came together, a **surprise bill of about 100 USD** arrived.

That bill taught the most important rule Smech Labs has: **never run on
billing you cannot see the bottom of.** Prepaid credits, capped plans,
servers you top up yourself.

## 3. Enter Claude

Smech had heard of Claude Code through NetworkChuck. He switched to Claude
Pro and tried it immediately. The first days hit the 5-hour limits; then the
workflow settled, and the real building began.

From then on, Smech and Claude worked as a pair: Smech decides, reviews and
signs; Claude writes, builds, tests and explains. Every commit says so:

```
Assisted-by: Claude Opus 5.5
Signed-off-by: Smech <smech@smech.xyz>
```

## 4. SmechOS

**SmechOS** is the flagship: a KDE Plasma distribution with its own package
format and tools.

- **spk**, the Smech Package Keeper, and the `.spkg` package format.
- A unified build script, `spk-compile.py`, that carried SmechOS from RC1 to
  RC3 and grew to more than 9,000 lines along the way.
- Deliberate choices: classic sudo and GNU coreutils, IWD for Wi-Fi.
- **RC4** freezes on Plasma 6.8 and ships on 2026-11-30.

Around it grew a ring of experiments: **NodeOS** (Plasma without systemd,
booting to a desktop in QEMU on 2026-11-01), **Smechdora**, a Yocto
prototype, and **Wonkit Linux**, a commercial fork.

## 5. Infrastructure, one server at a time

- A **Contabo VPS** for one job: an OpenClaw bot that sends Git patches by
  email. Claude Code applies them and opens the merge request. It was also the
  moment Smech trusted APIs again, through Claude's prepaid credits.
- A **Hetzner CX33** since September 2026, topped up by hand: an apt
  repository, a proxy, and a mail server once port 25 was unblocked.
  Containers everywhere.
- Code hosting split by purpose: GitHub for public work, GitLab for private
  work, Salsa for Debian packaging, on the long road toward becoming a Debian
  Developer.

## 6. November 2026: the tooling month

In a few days, Smech Labs went from "a distro" to "a toolchain of its own":

- **SmechGit** (from 2026-11-20): a lightweight forge where patches travel by
  email, like the Linux kernel and SourceHut. AGPL-3.0-or-later. It now runs
  at **git.smech.xyz** with login through **auth.smech.xyz**, both on HTTPS.
- **SSINCL**, "SSINCL Is Not Clear Linux": a Clear Linux-style base built
  from forks of Intel's Clear Linux tools and The Ur Project, fully
  cross-compiled from an Alpine seed, with a signed and reproducible `.spkg`
  v1 format. Its recipes will live in one repository, **SmechPorts**, all
  GPL-3.0-or-later.
- **SLAS**, the Smech Labs Authentication System: a hard fork of Authentik's
  open-source core, with every paywall removed, the proprietary parts left
  out of its history entirely, and its own logo.

Not everything went smoothly. Pushing about 2,874 repositories to GitLab at
once got the account blocked. The lesson went straight into the rulebook:
use the forge's own import tools, and show the plan and the volume first.

## 7. What Smech Labs believes

- **Mature dependencies, simple workflows.** Zero dependencies is not a
  virtue; well-tested crates and libraries are.
- **Credit the people whose work you build on.** Every fork keeps its
  upstream notices, and every package ships its license texts.
- **Licenses are rules, not suggestions.** If code is not free to use, it is
  left out and rebuilt from scratch.
- **Small and auditable beats big and clever.** SmechGit should feel like
  SourceHut, not like a social network.
- **Prepaid, capped and visible costs.** Always.

## 8. What comes next

- **RC4** ships; then **RC5, codename CDE**, puts the SSINCL tooling to the
  test, with automation and a short staging channel (`rolling-testing`
  before `rolling`), just like Clear Linux did.
- KDE Plasma on SSINCL, built from SmechPorts recipes.
- **smechlabs.org**, once funding arrives.
- Hardware dreams: the **Brick Server** on a Snapdragon 8 Elite board with
  postmarketOS, and **SmechTV** on a POWER9 Blackbird.
- Telling the story where it belongs: r/kde, and the Romanian Linux
  community on the RLUG mailing lists and at BLUG.

---

*Written by Smech and Claude, November 2026.*
