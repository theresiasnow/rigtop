#!/usr/bin/env bash
# Record that a PR review COMPLETED, and check that record before a merge.
#
# WHY A COMMENT, AND WHY A SCRIPT
# -------------------------------
# CLAUDE.md requires every PR to get a review that completes before it merges.
# A completed review used to leave no durable trace: the evidence lived only in
# a session transcript, which dies with `/clear`. A later session could not tell
# "reviewed and clean" from "never reviewed" -- and `reviewDecision: ""` is
# empty in BOTH cases, while green CI actively argues for the wrong reading.
# Measured on the six PRs merged before #1335: one marker, posted by hand.
#
# The marker is an HTML comment, mirroring the proven `<!-- agent-claim -->`
# pattern in claim_issue.sh: invisible when GitHub renders the body, exact to
# grep, and carried by the PR itself rather than by any agent's memory.
#
# WHY THE SHA IS NOT COMPARED AGAINST HEAD
# ----------------------------------------
# The obvious staleness test -- "reviewed SHA must equal HEAD" -- marks every
# CORRECTLY reviewed PR stale, because a review that finds anything then commits
# its own fixes ON TOP of the SHA it read. Verified on #1322: the marker pins
# 6f8864b5, HEAD is ad0314c7, and ad0314c7 IS that review's fix commit.
#
# Recording both SHAs is still not enough, and this is the part that decides
# whether the gate survives. pr-shepherd pushes CI fixes and a plan-doc
# write-back AFTER the marker is posted, and a rebase rewrites every SHA while
# changing nothing -- so SHA identity alone refuses exactly the PRs that were
# reviewed most carefully. Verified on the merged #1324: a migration renumber
# landed 4.5 minutes after a fanout that found 13 findings, and an
# identity-based gate would have blocked it.
#
# So freshness falls back to CONTENT: if the commits after the reviewed SHA
# changed no file, the review still covers what is about to merge. Content
# survives a rebase; a SHA does not. A gate that cries wolf gets switched off,
# and that is a worse outcome than no gate.
#
# FAIL CLOSED
# -----------
# Anything that prevents establishing a review -- gh failing, a malformed
# payload, an unknown HEAD -- exits 2, the same as "never reviewed". "The gate
# could not check" must never read as consent, because that is precisely when
# nobody is watching.
#
# USAGE
#   scripts/mark_reviewed.sh 1322 --shape full --reviewed 6f8864b5 \
#       --critical 0 --important 2 --minor 2 --fixes ad0314c7 --body findings.md
#   scripts/mark_reviewed.sh --check 1322      # before merging
#
# EXIT STATUS
#   0  marker posted, or --check found a review that still covers HEAD
#   1  usage / precondition error (bad arguments; a post that did not land)
#   2  --check could not establish a current review -- do NOT merge
#
# Callers gate on ANY non-zero from --check, not on 2 specifically.
#
# What --check does NOT do: it takes no view on the finding COUNTS a marker
# carries. A review that consciously accepted its findings is still a completed
# review, and deciding what may ship is the author's call, not this script's.
# The marker is also SELF-REPORTED -- it records that something claimed to
# review SHA X, which is the honest ceiling for an agent-driven loop. It proves
# an obligation was met, never that the review was any good.

set -euo pipefail

MARKER="<!-- agent-review -->"

die() { echo "mark_reviewed: $*" >&2; exit 1; }

command -v gh >/dev/null 2>&1 || die "gh CLI not found"
command -v python3 >/dev/null 2>&1 || die "python3 not found"

# --- which repo --------------------------------------------------------------
# MARK_REVIEWED_REPO if set, else the repo gh resolves for THIS checkout. There is
# deliberately no hardcoded default (#1977): this file is vendored byte-identical
# into sibling repos, and a default naming one repo makes every other copy read and
# post markers on THAT repo's PR of the same number -- a marker that can mint a pass
# for a PR nobody reviewed. An unresolvable repo is therefore a refusal, never a
# fallback; each caller maps it to its own fail-closed exit status.
#
# MARK_REVIEWED_REPO is an escape hatch, not a silent override: if it is set we
# STILL ask gh what it resolves for this checkout. If gh agrees (or cannot
# answer -- the escape hatch exists for checkouts gh cannot map), the env value
# is used as before. If gh resolves something DIFFERENT, that is a checkout
# pointed at repo A while the env var still says B: a marker posted there could
# mint a pass for a PR that was never reviewed in A. Refuse rather than guess.
# The gh lookup runs from the SCRIPT'S OWN directory, not the caller's CWD --
# resolution must not depend on where this script happens to be invoked from.
# _RESOLVE_REPO_ERR is populated by _resolve_repo on failure, but the usual
# call site is `REPO="$(_resolve_repo)"`, which runs the function in a
# subshell -- a plain variable assignment made there never reaches the
# parent shell. So the message is round-tripped through a temp file instead,
# read back by the caller right after the command substitution returns.
_RESOLVE_REPO_ERR=""
_RESOLVE_REPO_ERR_FILE="$(mktemp 2>/dev/null || echo /tmp/mark_reviewed_repo_err.$$)"
trap 'rm -f "$_RESOLVE_REPO_ERR_FILE"' EXIT
_resolve_repo() {
  : > "$_RESOLVE_REPO_ERR_FILE"
  local env_r="${MARK_REVIEWED_REPO:-}"
  local gh_r
  gh_r="$(cd "$(dirname "${BASH_SOURCE[0]}")" && gh repo view --json nameWithOwner --jq .nameWithOwner 2>/dev/null)"
  local gh_ok=$?
  # gh can succeed with junk; passing that as --repo is the fail-open direction.
  if [[ $gh_ok -ne 0 || -z "$gh_r" || ! "$gh_r" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; then
    gh_ok=1
    gh_r=""
  fi

  if [[ -n "$env_r" ]]; then
    if [[ ! "$env_r" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; then
      printf '%s' "MARK_REVIEWED_REPO is not a valid owner/name: ${env_r}" > "$_RESOLVE_REPO_ERR_FILE"
      return 1
    fi
    if [[ $gh_ok -eq 0 && "$gh_r" != "$env_r" ]]; then
      printf '%s' "MARK_REVIEWED_REPO=${env_r} but this checkout resolves to ${gh_r} -- refusing rather than guessing which repo's PR this is. If ${env_r} is correct for this ONE command, re-run with MARK_REVIEWED_REPO=${env_r} for this command only (do not export it globally)." > "$_RESOLVE_REPO_ERR_FILE"
      return 1
    fi
    # gh agrees, or gh could not resolve at all -- the env value is the escape
    # hatch for exactly that second case.
    printf '%s' "$env_r"
    return 0
  fi

  if [[ $gh_ok -eq 0 ]]; then
    printf '%s' "$gh_r"
    return 0
  fi
  printf '%s' "cannot resolve this checkout's GitHub repo (set MARK_REVIEWED_REPO=owner/name for this command only)" > "$_RESOLVE_REPO_ERR_FILE"
  return 1
}
_resolve_repo_err() { cat "$_RESOLVE_REPO_ERR_FILE" 2>/dev/null; }
REPO=""

# --- the parser, shared by --check and by the post-verify re-read ----------
# Held in one place so the two readers cannot drift apart in their notion of
# what "fresh" means (#1053: two sides derived from one source prove nothing --
# here the point is the opposite, that one CONSUMER must not be reimplemented
# twice and disagree with itself).
_verdict() {
  local pr="$1"
  local raw status
  # `gh` failing is NOT a verdict. Capture its exit status explicitly rather
  # than letting a pipeline swallow it: an auth expiry or rate limit must fail
  # CLOSED (the caller maps this to exit 2), never read as "reviewed".
  raw="$(gh pr view "$pr" --repo "$REPO" --json comments,headRefOid 2>/dev/null)" || return 1
  [[ -n "$raw" ]] || return 1

  printf '%s' "$raw" | python3 -c '
import json, re, sys

marker = "<!-- agent-review -->"
try:
    d = json.load(sys.stdin)
except ValueError:
    print("ERROR\t\t")          # malformed payload is not a verdict either
    raise SystemExit

# `.get(k, default)` returns None when the key exists with a JSON null, so the
# default never applies -- hence `or ""`. An unknown HEAD must never be treated
# as freshness: "" makes every `s.startswith(head)` true, which is the
# fail-OPEN direction on a merge gate.
head = (d.get("headRefOid") or "").lower()
if not re.fullmatch(r"[0-9a-f]{40}", head):
    print("ERROR\t\t")
    raise SystemExit

def shas(text):
    """Backticked git SHAs, at git`s own 7-char abbreviation floor.

    The floor is what makes a prefix compare safe: without it a marker reading
    `a` prefix-matches one HEAD in sixteen, and a 1-char SHA can never go stale,
    which silently converts the gate into a no-op for that PR.
    """
    return [m.lower() for m in re.findall(r"`([0-9a-f]{7,40})`", text)]

# Last marker wins: a re-review supersedes an earlier one.
seen = None
for c in d.get("comments", []):
    body = c.get("body", "")
    # The marker must OPEN the comment. Plain containment lets a comment that
    # merely QUOTES the format -- a docs snippet, this PR`s own description, an
    # agent explaining the convention -- satisfy the gate by accident.
    if not body.lstrip().startswith(marker):
        continue
    # Only the FIELD BLOCK counts -- the leading run of "- **key:** value"
    # lines, stopping at the first heading or table row. An attached findings
    # table is free text that can name arbitrary SHAs ("see baseline `abc1234`",
    # or a row quoting a commit it did not produce), and a disposition cell in
    # there must not be able to mint freshness. Cutting at the first BLANK line
    # instead is wrong: the real #1322 marker puts a prose sentence and a blank
    # line between the marker and its fields, so that rule drops every field.
    header = []
    for ln in body.lstrip()[len(marker):].splitlines():
        st = ln.strip()
        if st.startswith("#") or st.startswith("|"):
            break
        header.append(ln)
    header = "\n".join(header)
    rec = {"reviewed": "", "fixes": [], "shape": ""}
    for line in header.splitlines():
        # Strip the markdown the marker is WRITTEN in before matching: the field
        # is emitted as "- **reviewed SHA:** `abc1234`", so the label carries a
        # bold marker on BOTH sides of the colon. Stripping only the leading
        # "-* " leaves the value as "** `abc1234`", which then matches no SHA --
        # the parser looked like it worked (the label prefix still matched) and
        # every marker read STALE.
        t = line.strip().lstrip("-*+ \t").strip()
        low = t.lower()
        if low.startswith("reviewed sha:"):
            got = shas(t)
            rec["reviewed"] = got[0] if got else ""
        elif low.startswith("fix shas:"):
            rec["fixes"] += shas(t)
        elif low.startswith("shape:"):
            rec["shape"] = t.split(":", 1)[1].strip().strip("*").strip()
        elif low.startswith("disposition:"):
            # A hand-written marker (the #1322 template the issue offers) names
            # its fix commit only in prose: "all 4 fixed in `ad0314c7`". Such a
            # review IS complete, so recover the SHA rather than calling it
            # stale -- refusing a real review is what gets a gate switched off.
            # Confined to the header block above, so a findings table cannot
            # reach this branch.
            rec["fixes"] += shas(t)
    seen = rec

if seen is None:
    print("NONE\t\t")
    raise SystemExit

accounted = [x for x in ([seen["reviewed"]] + seen["fixes"]) if x]
# A full 40-char headRefOid only ever needs the one direction; the reverse
# compare added false matches and nothing else.
fresh = any(head.startswith(x) for x in accounted)
print(("FRESH" if fresh else "SUPERSEDED") + "\t" + (seen["reviewed"] or "?") + "\t" + head[:8])
'
}

# Did the commits that landed after the review actually CHANGE anything it read?
#
# This is the difference between a gate that survives and one that gets switched
# off in a week. The reviewed SHA is not HEAD in the normal, correct flow:
# pr-shepherd pushes CI fixes (its Step 6) and a plan-doc write-back (Step 8)
# AFTER the marker is posted, and a rebase rewrites every SHA outright. Judging
# staleness by SHA identity therefore refuses exactly the PRs that were reviewed
# most carefully -- verified on the merged #1324, where a migration renumber
# landed 4.5 minutes after a fanout that found 13 findings.
#
# So compare CONTENT: if the tree is unchanged since the reviewed SHA, the
# review still covers what is about to merge. Content survives a rebase; a SHA
# does not. All-or-nothing; see the note inside _content_unchanged_since.
_content_unchanged_since() {
  local reviewed="$1" head="$2"
  git rev-parse --verify --quiet "${reviewed}^{commit}" >/dev/null 2>&1 || return 1
  git rev-parse --verify --quiet "${head}^{commit}" >/dev/null 2>&1 || return 1
  # Empty diff => the post-review commits changed no file at all (the rebase and
  # plan-doc-only cases). `--` with no paths keeps this a pure content compare.
  # Path-aware filtering (skip paths a review "does not read") was considered
  # and deliberately NOT implemented -- #1401. Any changed file at all fails
  # this check; do not "restore" a pathspec here, one was never dropped.
  [[ -z "$(git diff --name-only "${reviewed}" "${head}" -- 2>/dev/null)" ]]
}

# --- check ----------------------------------------------------------------
if [[ "${1:-}" == "--check" ]]; then
  pr="${2:-}"
  [[ -n "$pr" ]] || die "usage: $0 --check <pr>"
  # A bare number ONLY. `gh pr view` also accepts a URL or a branch, and a URL
  # positional silently OVERRIDES --repo (verified against real gh: a cli/cli
  # URL returned cli/cli#1 despite --repo naming this repo). The marker would
  # then be read from a repo the caller does not control, which is the #1279
  # shape -- enforce containment on the RESOLVED target, not on a config value
  # sitting next to it.
  [[ "$pr" =~ ^[0-9]+$ ]] || die "PR must be a bare number, got: ${pr}"

  # Exit 2, not 1: a gate that cannot tell WHICH repo to read has not established
  # a review, the same as a gh outage below.
  if ! REPO="$(_resolve_repo)"; then
    echo "mark_reviewed: $(_resolve_repo_err)" >&2
    echo "mark_reviewed: review status UNVERIFIABLE — refusing. Do NOT merge." >&2
    exit 2
  fi

  # A read failure is NOT a usage error: the gate could not establish that a
  # review happened, and an unverifiable review must fail CLOSED exactly like an
  # absent one. Exiting 1 here would let a caller keyed on "exit 2 = do not
  # merge" wave a PR through during a gh outage -- the gate disabling itself
  # precisely when nobody is watching.
  if ! verdict="$(_verdict "$pr")"; then
    echo "mark_reviewed: cannot read PR #${pr} in ${REPO} (gh failed)." >&2
    echo "mark_reviewed: review status UNVERIFIABLE — refusing. Do NOT merge." >&2
    exit 2
  fi
  status="$(printf '%s' "$verdict" | cut -f1)"
  reviewed="$(printf '%s' "$verdict" | cut -f2)"
  head="$(printf '%s' "$verdict" | cut -f3)"

  case "$status" in
    FRESH)
      echo "mark_reviewed: #${pr} in ${REPO} reviewed at ${reviewed} (HEAD ${head}) — OK to merge"
      exit 0 ;;
    SUPERSEDED)
      # Commits landed after the review. Before refusing, ask whether they
      # actually CHANGED anything: pr-shepherd pushes CI fixes and a plan-doc
      # write-back after the marker by design, and a rebase rewrites every SHA
      # while preserving content. Refusing those would refuse the PRs that were
      # reviewed most carefully -- #1324 is a merged example.
      if _content_unchanged_since "$reviewed" "$head"; then
        echo "mark_reviewed: #${pr} in ${REPO} reviewed at ${reviewed}; later commits changed no files at all (rebase or plan-doc-only) — OK to merge"
        exit 0
      fi
      echo "mark_reviewed: #${pr} has a STALE review marker." >&2
      echo "mark_reviewed: reviewed ${reviewed}, but HEAD is now ${head} — commits landed after the review" >&2
      echo "mark_reviewed: and they changed files the review has not seen." >&2
      echo "mark_reviewed: re-review the new commits (or re-run with --fixes <sha>). Do NOT merge." >&2
      exit 2 ;;
    ERROR)
      echo "mark_reviewed: #${pr} returned no usable HEAD — review status UNVERIFIABLE." >&2
      echo "mark_reviewed: refusing rather than guessing. Do NOT merge." >&2
      exit 2 ;;
    NONE)
      echo "mark_reviewed: #${pr} has NO review marker — it was never reviewed." >&2
      echo "mark_reviewed: run /pr-review-and-fix. A green CI is not a review (CLAUDE.md)." >&2
      echo "mark_reviewed: do NOT merge until the review completes or the skip is named explicitly." >&2
      exit 2 ;;
    *) die "unexpected verdict: ${verdict}" ;;
  esac
fi

# --- post -----------------------------------------------------------------
pr="${1:-}"
[[ -n "$pr" ]] || die "usage: $0 <pr> --shape S --reviewed SHA [--critical N] [--important N] [--minor N] [--fixes SHA,SHA] [--body FILE]"
shift

shape="" reviewed="" fixes="" body_file=""
critical=0 important=0 minor=0
lens=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --shape)     shape="${2:-}";     shift 2 ;;
    --reviewed)  reviewed="${2:-}";  shift 2 ;;
    --fixes)     fixes="${2:-}";     shift 2 ;;
    --critical)  critical="${2:-}";  shift 2 ;;
    --important) important="${2:-}"; shift 2 ;;
    --minor)     minor="${2:-}";     shift 2 ;;
    --lens)      lens="${2:-}";      shift 2 ;;
    --body)      body_file="${2:-}"; shift 2 ;;
    *) die "unknown argument: $1" ;;
  esac
done

[[ -n "$shape"    ]] || die "--shape is required (e.g. 'full fanout (5 agents)' or 'prose (single accuracy reviewer)')"
[[ -n "$reviewed" ]] || die "--reviewed <sha> is required — a review with no SHA cannot be told from a stale one"
# git's own abbreviation floor. Without it a 1-char value prefix-matches one
# HEAD in sixteen and can never go stale, silently making the gate a no-op.
[[ "$reviewed" =~ ^[0-9a-f]{7,40}$ ]] || die "--reviewed must be a 7-40 char hex SHA, got: ${reviewed}"
if [[ -n "$fixes" ]]; then
  for f in ${fixes//,/ }; do
    [[ "$f" =~ ^[0-9a-f]{7,40}$ ]] || die "--fixes entries must be 7-40 char hex SHAs, got: ${f}"
  done
fi
[[ "$pr" =~ ^[0-9]+$ ]] || die "PR must be a bare number, got: ${pr}"
for n in "$critical" "$important" "$minor"; do
  [[ "$n" =~ ^[0-9]+$ ]] || die "finding counts must be non-negative integers, got: ${n}"
done
[[ -z "$body_file" || -f "$body_file" ]] || die "--body file not found: ${body_file}"

body="${MARKER}
Reviewed by an automated agent.

- **shape:** ${shape}
- **reviewed SHA:** \`${reviewed}\`"
if [[ -n "$fixes" ]]; then
  rendered=""
  for f in ${fixes//,/ }; do rendered="${rendered:+${rendered}, }\`${f}\`"; done
  body="${body}
- **fix SHAs:** ${rendered}"
fi
body="${body}
- **findings:** ${critical} critical, ${important} important, ${minor} minor"

# The per-lens tally (#1966). Optional: repos adopt the shared skill's `--lens`
# at different times, and a marker without one must still post and read fresh.
#
# Validated but NOT normalised. Zeros are meaningful — a lens that ran and found
# nothing is evidence, while an absent key means it never ran, and those support
# opposite conclusions — so nothing here prunes, reorders or rewrites the value.
# The label is a cross-repo contract (downstream parsers key on it); see the
# marker contract in `pr-review-and-fix/references/review-marker.md` (claude-skills)
# before renaming it.
#
# Keys are the five SHARED lens values -- `correctness|architecture|security|tests|
# domain` -- the wire vocabulary of the shared pr-review-and-fix skill (#2071). NOT
# this repo's `subagent_type` names (`review-architecture`, ...) or slot labels
# (`5a`..`5d`): #1966 once accepted those, PR #2017 posted them, and a tally keyed on
# agent names cannot be summed across PRs or repos. The slot -> lens mapping lives in
# the slot table of `.claude/skills/pr-review-and-fix/references/review-mandates.md`.
# A subset is fine (zeros are meaningful, a lens that did not run is simply absent).
# The vocabulary is mirrored from `pr-review-and-fix/SKILL.md` in
# `Anaxiatech-AB/claude-skills`, section "The five enum values are the WIRE vocabulary
# for `lens` and `--lens`"; the local half (this regex vs the slot table's `lens`
# column) is pinned by test_mark_reviewed.sh case 19h.
#
# Anchored at both ends, name=count only: this is a security property, not just
# shape-checking -- it is what keeps shell metacharacters, backticks, `$(`,
# newlines, and markdown/HTML out of a body that gets posted to GitHub. Do not
# relax the anchors or the `=[0-9]+` shape when widening what a NAME may contain.
#
# A malformed tally DEGRADES rather than aborts: the tally is optional
# enrichment, but the marker below it is the MERGE GATE (--check refuses a PR
# with no marker at all), and `die` here fired before the marker was posted --
# losing the gate to protect an optional field is the wrong trade. Optional
# whitespace after the comma is accepted (not normalised) because the Python
# consumer (scripts/agent_outcomes.py) already strips it on read, so rejecting
# it here only makes the emitter stricter than the one caller that matters.
if [[ -n "$lens" ]]; then
  _lens_name='(correctness|architecture|security|tests|domain)'
  _lens_ok=0
  if [[ "$lens" =~ ^${_lens_name}=[0-9]+(,[[:space:]]*${_lens_name}=[0-9]+)*$ ]]; then
    _lens_ok=1
    # A repeated key is malformed: the slot table maps 5a-5d all to `domain`, so
    # `domain=1,domain=2` is the likely mistake, and agent_outcomes.py keeps only the
    # LAST pair of a dict-parsed tally, silently losing the rest.
    _lens_seen=","
    IFS=',' read -r -a _lens_pairs <<< "$lens"
    for _lens_pair in "${_lens_pairs[@]}"; do
      _lens_key="${_lens_pair%%=*}"
      _lens_key="${_lens_key#"${_lens_key%%[![:space:]]*}"}"
      case "$_lens_seen" in *",${_lens_key},"*) _lens_ok=0 ;; esac
      _lens_seen="${_lens_seen}${_lens_key},"
    done
  fi
  if [[ "$_lens_ok" -eq 1 ]]; then
    body="${body}
- **lens:** ${lens}"
  else
    echo "mark_reviewed: WARNING — --lens value is malformed, repeats a key, or uses a name outside the five shared lenses, posting marker WITHOUT a tally." >&2
    echo "mark_reviewed: got: ${lens}" >&2
    echo "mark_reviewed: expected comma-separated name=count pairs, each key once, over correctness|architecture|security|tests|domain, e.g. correctness=2,architecture=0" >&2
  fi
fi

if [[ -n "$body_file" ]]; then
  body="${body}

$(cat "$body_file")"
fi

REPO="$(_resolve_repo)" \
  || die "$(_resolve_repo_err); nothing posted"

gh pr comment "$pr" --repo "$REPO" --body "$body" >/dev/null \
  || die "failed to post marker on #${pr}"

# --- verify the marker READS BACK as fresh --------------------------------
# Posting is not the goal; being readable by --check is. A marker whose SHAs do
# not account for HEAD is worse than none: it looks like a completed review and
# the merge gate would reject it at the worst moment. Fail loudly here instead.
if ! verdict="$(_verdict "$pr")"; then
  echo "mark_reviewed: WARNING — marker posted on #${pr}, but the read-back failed." >&2
  echo "mark_reviewed: cannot confirm it is visible to --check. Verify by hand." >&2
  exit 1
fi
status="$(printf '%s' "$verdict" | cut -f1)"
read_back="$(printf '%s' "$verdict" | cut -f2)"

# Confirm the marker read back is THIS one. `_verdict` returns the LAST marker
# on the PR, so a pre-existing marker would otherwise satisfy this check and
# report success on a comment that never landed.
if [[ "$read_back" != "$reviewed" ]]; then
  echo "mark_reviewed: WARNING — posted on #${pr}, but the marker read back names ${read_back}, not ${reviewed}." >&2
  echo "mark_reviewed: the comment may not have landed. Verify by hand." >&2
  exit 1
fi
if [[ "$status" != "FRESH" ]]; then
  echo "mark_reviewed: NOTE — marker posted on #${pr} reads back as ${status}." >&2
  echo "mark_reviewed: HEAD is not directly accounted for by --reviewed/--fixes;" >&2
  echo "mark_reviewed: --check will fall back to comparing content. Pass --fixes <sha> to pin it exactly." >&2
  exit 1
fi

echo "mark_reviewed: #${pr} in ${REPO} reviewed at ${reviewed} (${critical}C/${important}I/${minor}M)"
exit 0
