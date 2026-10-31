# Smech Labs Roles (DRAFT)

Status: draft for discussion. Not adopted. Items marked **[OPEN]** are
undecided; the wording of every requirement below is Smech's, only the
structure is added.

Purpose: these roles are human-rememberable names for the governance model in
`GOVERNANCE.md`. They don't create a second authority structure. Veto weights,
succession and the release safeguards stay defined in `GOVERNANCE.md`; this
document says what each named role is, how you get it and what it lets you do.

Every role is said with "Smech Labs" in front: Smech Labs Developer, Smech
Labs Admin, and so on. The short forms are SLF, SLSF, SLC, SLP, SLD and SLA.

## 1. Overview

| Role | Short | Time and sponsorship | Gains |
|---|---|---|---|
| Smech Labs Contributor | SLC | One full week of contribution history | Recognition as a contributor |
| Smech Labs Packager | SLP | At least 3 months of history and at least 2 advocates | Limited upload rights, top-level group namespaces, CI/CD pipelines |
| Smech Labs Developer | SLD | At least 8 months of history, at least 4 advocates, approval from 10 SLDs or 20 SLPs, and a video call | Full upload rights, all SLP benefits, a full inbox, Trusted Maintainer status |
| Smech Labs Admin | SLA | Elected from the most skilled SLDs | Runs infrastructure |
| Smech Labs Founder | SLF | Cannot be earned or changed | Stewarded, never replaced |
| Smech Labs Steward Founder | SLSF | Stewards the Founder role | Holds the Founder seat |

## 2. Roles

### Smech Labs Contributor (SLC)

Earned after a full week of contribution history. This is just a
contributor: nothing beyond the title.

### Smech Labs Packager (SLP)

The equivalent of a Debian Maintainer.

- **Requirements:** at least 3 months of contribution history and at least
  2 advocates.
- **Rights:**
  - Limited upload rights to the repositories, unless a fellow SLD changes
    them. **[OPEN]** what "limited" means (for example, per-package
    permissions granted by an SLD).
  - Create top-level group namespaces.
  - Run CI/CD pipelines.

### Smech Labs Developer (SLD)

The equivalent of a Debian Developer. An SLD is a Trusted Maintainer in
`GOVERNANCE.md`: the status is earned by meeting these thresholds, not
granted at anyone's discretion.

- **Requirements:**
  - At least 8 months of contribution history.
  - At least 4 advocates.
  - Approval from 10 existing SLDs, or from 20 SLPs.
  - A video call to prove that a human is behind the GPG keys. This is not
    identity disclosure: no name and no ID are required. No ID verification
    is needed, because master keys are signed with an EU eID, so the
    structure already ties the key to a person. **[OPEN]** legal check on
    that claim, and what the call must show (see section 5).
- **Rights:**
  - Full upload rights to the repositories.
  - Everything an SLP has.
  - A full inbox: a real mailbox, not an alias. This is permanent: it does
    not change as the project grows.
  - Trusted Maintainer veto weight (40) under `GOVERNANCE.md`.

### Smech Labs Founder (SLF) and Steward Founder (SLSF)

The Founder role can never change. It can only be stewarded. Someone who
stewards the role is a **Smech Labs Steward Founder (SLSF)**. How stewardship
passes on is already defined in `GOVERNANCE.md` section 3 (succession).

### Smech Labs Admin (SLA)

The role that handles infrastructure: Smech Labs Redodo, sites, email
inboxes and the like.

- **How it's filled:** the most skilled SLDs in this area are put into an
  internal election. The one with the most votes becomes an SLA and joins
  the admin group.
- **[OPEN]** who votes, how many seats there are, term length.

## 3. Mapping to GOVERNANCE.md

| Role here | Role in `GOVERNANCE.md` |
|---|---|
| SLF | The Founder seat: one at a time, the 50-weight veto. The seat never changes. |
| SLSF | Whoever holds the Founder seat now, including after a succession election. |
| SLD | Trusted Maintainer (weight 40). Earned through the thresholds above. |
| SLD in the Founder's pool | Pseudo-Founder: still designated by the Founder, chosen from SLDs. |
| SLP, SLA | Added to `GOVERNANCE.md` section 8. |
| SLC | Contributor |

## 4. Losing and regaining roles, and leaving

- A role is lost only through misconduct. **[OPEN]** what counts as
  misconduct.
- Inactivity never costs anyone a role.
- A lost role can be regained through an appeal, if it is approved.
  **[OPEN]** who decides appeals.
- **Leaving informally:** the person's data is kept.
- **Leaving formally:** the person gets 120 days to migrate their data.
  After that, their data is scrubbed.

## 5. Bootstrap and drafting notes (not part of the policy)

1. **Bootstrap [OPEN].** Approval from 10 SLDs or 20 SLPs is impossible on
   day one. The first SLDs and SLPs need an initial appointment rule, for
   example "the Founder appoints the initial set, then the thresholds
   apply".
2. **Veto weight grows with the SLD count.** Every SLD is a weight-40
   Trusted Maintainer, so any two of them (80) outweigh the Founder's 50.
   `GOVERNANCE.md` section 2 says no single vetoer or even several together
   can override the Founder, which won't stay true as the SLD count grows.
   Decide whether SLDs keep weight 40, or whether the weights scale.
3. **What the video call has to show.** "A human behind the keys" needs a
   concrete test, for example signing a fresh challenge live while on the
   call. Decide whether the camera must be on, whether the call is
   recorded, who attends, and what the call may never ask for (names, ID).
4. **The EU eID claim needs a legal check.** The idea is that master keys
   signed with an EU eID make separate ID checks unnecessary. I can't
   confirm that: it depends on what is signed, who holds the certificates,
   and what happens for contributors without an EU eID. Treat it as an
   assumption until someone qualified reviews it.
5. **"Equivalent of a Debian Maintainer / Developer"** is a comparison, not
   a definition. The policy states the actual rights.
6. **Namespaces and CI/CD** are abuse targets (spam projects, mining on
   runners). Misconduct (section 4) is now the only way to lose the role, so
   say that this counts.
7. **Contribution history.** Define what counts, so it can't be gamed.
8. **Separation of duties.** `GOVERNANCE.md` section 8 says the section 6
   safeguards apply to Admins too.
9. **Scrubbing.** What "scrub" covers (repos, mailbox, forks, signed
   commits) and what stays for the project's record (for example commits
   already merged).
