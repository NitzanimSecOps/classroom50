#!/usr/bin/env python3
"""Codo-sync: push graded classroom50 submissions to the autograder backend.

Plan B — team + Release driven, so NO roster.csv / scores.json ever land in the
public config repo. The roster is the classroom's **secret GitHub team**
(`classroom50-<classroom>`, private membership); grades live in Codo, so we read
each graded `result.json` straight from the student repos' `submit/*` **Releases**
(no `collect_scores`, no `scores.json`). For each result we POST to the backend's
`/codo-submit` (X-Collector-Key), which resolves the identity binding and records the
Codo submission. Idempotent on the backend per (owner, slug, submission).

Env (set by codo-sync.yaml):
  CODO_API_BASE           backend base URL, e.g. https://gradfn....azurewebsites.net
  CODO_COLLECTOR_KEY      shared key the backend accepts as X-Collector-Key (secret)
  GH_TOKEN                PAT that can read the secret team + student repo releases
                          (reuse CLASSROOM50_SERVICE_TOKEN)
  CLASSROOM_FILTER        optional single-classroom limit
  DRY_RUN=1               walk + print payloads, skip the POST
  FULL_SWEEP=1            full sweep requested (workflow_dispatch full=true)
  DAILY_SWEEP=1           the daily cron fired (a full sweep)
  RECONCILE=1             gap report; implies a full sweep
  GITHUB_REPOSITORY, GITHUB_RUN_ID   (set by Actions) find the previous run of this workflow

Cost model: the org's repos are listed ONCE per run. Only repos that exist (exact
`<classroom>-<slug>-<login>` names) are visited, and by default only those pushed in the
last LOOKBACK_H hours; only `submit/*` releases published in that window are downloaded
and POSTed. A FULL sweep skips nothing. A sweep is full when requested, on the daily cron,
on RECONCILE, or when the previous run of this workflow is missing, unreadable or older
than STALE_H (so a long outage can't leave a gap bigger than the lookback).
"""
import json
import os
import pathlib
import re
import sys
import time
from datetime import datetime, timedelta, timezone
import urllib.error
import urllib.request

GH_API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
_SHA_RE = re.compile(r"/commit/([0-9a-fA-F]{7,40})")

# Transient GitHub failures worth retrying: rate-limit + the 5xx family. A partial
# GitHub incident (e.g. the 2026-08 runner-group one) shouldn't abort a whole sweep
# mid-roster — retry with backoff, then let the error surface so the NEXT sweep re-reads.
_RETRY_CODES = {429, 500, 502, 503, 504}

LOOKBACK_H = 72          # lookback window for repo pushes and release publication
STALE_H = 66             # previous run older than this -> full (leaves 6 h of overlap)
WORKFLOW_FILE = "codo-sync.yaml"
WORKFLOW_PATH = f".github/workflows/{WORKFLOW_FILE}"
_gh_calls = 0            # every HTTP request sent to GH_API (each page, each retry attempt)


def _urlopen_retry(req, timeout=30, tries=4, base=1.5):
    """urlopen with exponential backoff on transient failures (429/5xx + URLError).
    Non-transient HTTPError (404/403/…) raises immediately so callers keep their
    existing handling; the last attempt re-raises whatever failed."""
    global _gh_calls
    for i in range(tries):
        if req.full_url.startswith(GH_API):
            _gh_calls += 1
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code not in _RETRY_CODES or i == tries - 1:
                raise
            print(f"::warning::GitHub {e.code} on {req.full_url} — retry {i + 1}/{tries - 1}")
        except urllib.error.URLError as e:
            if i == tries - 1:
                raise
            print(f"::warning::GitHub unreachable ({e.reason}) — retry {i + 1}/{tries - 1}")
        time.sleep(base * (2 ** i))


# ---- GitHub reads (secret team + student repo releases) ----------------------
def _headers(token, accept="application/vnd.github+json"):
    return {"Authorization": f"Bearer {token}", "Accept": accept,
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "classroom50-codo-sync"}


def _gh(path, token, accept="application/vnd.github+json"):
    req = urllib.request.Request(GH_API + path, headers=_headers(token, accept))
    with _urlopen_retry(req, timeout=30) as r:
        return r.read()


def _gh_paged(path, token):
    """GET a paginated list endpoint, following `Link: rel=next`. Returns all items,
    so large rosters / release histories aren't silently truncated at 100."""
    sep = "&" if "?" in path else "?"
    url = GH_API + path + f"{sep}per_page=100"
    items = []
    while url:
        req = urllib.request.Request(url, headers=_headers(token))
        with _urlopen_retry(req, timeout=30) as r:
            items.extend(json.loads(r.read().decode()))
            link = r.headers.get("Link", "") or ""
        url = None
        for part in link.split(","):
            if 'rel="next"' in part and "<" in part and ">" in part:
                url = part[part.find("<") + 1:part.find(">")]
    return items


def team_members(org, classroom, token):
    try:
        return [m["login"] for m in _gh_paged(f"/orgs/{org}/teams/classroom50-{classroom}/members", token)]
    except urllib.error.HTTPError as e:
        if e.code == 404:
            print(f"::warning::no secret team classroom50-{classroom}; skipping")
            return []
        if e.code == 403:
            print(f"::error::403 reading team classroom50-{classroom} members — the token "
                  f"(CLASSROOM50_SERVICE_TOKEN) needs org 'Members: read' (fine-grained PAT) "
                  f"or 'read:org' (classic). It reads the secret team as the Plan-B roster.")
        raise


def repo_collaborators(org, repo, token):
    return [c["login"] for c in _gh_paged(f"/repos/{org}/{repo}/collaborators", token)]


def credited_logins(org, repo, result, roster, token):
    """Who to credit for this result. Individual → the owner. Group → the owner PLUS
    every repo collaborator on the roster (case-insensitive), matching classroom50's
    collect_scores: crediting is gated on roster membership, not collaborator
    permission; a non-rostered collaborator (staff/org-owner) is never credited. On a
    collaborator-read failure, degrade to owner-only. `roster` is a lowercased set."""
    owner = result.get("owner", "")
    if (result.get("assignment_type") or "").lower() != "group":
        return [owner] if owner else []
    try:
        collabs = repo_collaborators(org, repo, token)
    except urllib.error.HTTPError:
        print(f"::warning::{repo}: can't read collaborators; crediting owner only")
        return [owner]
    out, seen, ownerk = [], set(), owner.lower()
    for login in [owner, *collabs]:
        k = login.lower()
        if k != ownerk and k not in roster:
            continue
        if k not in seen:
            seen.add(k)
            out.append(login)
    return out


def _ts(value):
    """ISO-8601 GitHub timestamp -> aware datetime, or None if absent/unparseable."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def repo_results(org, repo, token, cutoff=None, stats=None):
    """Yield each result.json (dict) from `repo`'s submit/* releases. A 404 means
    the student never accepted/submitted — not an error. With a `cutoff`, only releases
    PUBLISHED at/after it are downloaded (`created_at` is the commit time and can be days
    older than the tag); each skipped one adds 1 to stats["old_skipped"]. A null
    `published_at` counts as recent. `stats` also gets "saw_release" for the reconciler."""
    stats = stats if stats is not None else {}
    try:
        releases = _gh_paged(f"/repos/{org}/{repo}/releases", token)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return
        raise
    for rel in releases:
        if not str(rel.get("tag_name", "")).startswith("submit/"):
            continue
        stats["saw_release"] = True
        published = _ts(rel.get("published_at"))
        if cutoff is not None and published is not None and published < cutoff:
            stats["old_skipped"] = stats.get("old_skipped", 0) + 1
            continue
        for asset in rel.get("assets", []):
            if asset.get("name") == "result.json":
                raw = _gh(f"/repos/{org}/{repo}/releases/assets/{asset['id']}", token,
                          accept="application/octet-stream")
                try:
                    yield json.loads(raw.decode())
                except Exception:  # noqa: BLE001
                    print(f"::warning::{repo}: unparseable result.json in {rel.get('tag_name')}")


def assignment_slugs(root, classroom):
    path = pathlib.Path(root) / classroom / "assignments.json"
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return [a["slug"] for a in (data.get("assignments") or []) if isinstance(a, dict) and a.get("slug")]


# ---- result.json -> /codo-submit body ---------------------------------------
def graded_sha(result):
    m = _SHA_RE.search(result.get("commit") or "")
    if m:
        return m.group(1)
    sub = result.get("submission") or ""
    return sub.rsplit("-", 1)[-1] if "-" in sub else ""


def submission_code(result):
    """The `code` blob Codo stores for the submission. Codo keeps `code` as a
    {filename: contents} object (an empty string 500s the json column), and its editor
    shows those files to a teacher opening the submission. The GitHub repo IS the real
    submission, so instead of null we put a single pointer file there — giving the
    teacher a click-through to the repo/commit right from the Codo submission view.
    Returns None if we can't derive the repo (then the backend sends null, as before)."""
    repo = (result.get("commit") or "").split("/commit/")[0]
    if not repo:
        return None
    tests = result.get("tests") or []
    passed = sum(1 for t in tests if t.get("passed"))
    body = (
        "# This exercise is graded on GitHub - the repository IS the submission.\n"
        f"# repo:    {repo}\n"
        f"# commit:  {graded_sha(result)}\n"
        f"# release: {result.get('release', '')}\n"
        f"# result:  {passed}/{len(tests)} tests passed "
        "(full log in the repo's Actions run)\n"
    )
    return {"submission.py": body}


def to_payload(result, login=None):
    """`login` overrides the credited student (group members); defaults to owner."""
    tests = [{"name": t.get("test-name") or t.get("name") or "?",
              "passed": bool(t.get("passed")),
              "score": int(t.get("score", 0) or 0)}
             for t in (result.get("tests") or [])]
    return {"github_login": login or result["owner"], "slug": result["assignment"],
            "release_tag": result["submission"],
            "result": {"tests": tests, "code": submission_code(result),
                       "graded_sha": graded_sha(result),
                       "committed_time": result.get("datetime", "")}}


def _decode_body(raw):
    """Backend reply -> dict. A non-JSON body (Azure's plain-text 503 "The service is
    unavailable.", an HTML error page) must not raise: it would abort the whole
    classroom instead of counting one failed row (2026-12-02, run 46938473348)."""
    text = raw.decode(errors="replace")
    try:
        body = json.loads(text or "null")
    except ValueError:
        return {"error": text.strip()[:200]}
    return body if isinstance(body, dict) or body is None else {"error": str(body)[:200]}


def is_unbound(status, body):
    """gradfn's 404 for a student with no GitHub->Codo binding
    (grader/codo_submit.py: "'<login>' is not bound to a Codo account"). Other 404s,
    e.g. "no task mapping", are real failures."""
    return status == 404 and "is not bound to a Codo account" in str((body or {}).get("error"))


def submit(api_base, class_id, payload, key):
    url = f"{api_base.rstrip('/')}/api/classes/{class_id}/codo-submit"
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json", "X-Collector-Key": key})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return getattr(r, "status", 200), _decode_body(r.read())
    except urllib.error.HTTPError as e:
        return e.code, _decode_body(e.read())
    except urllib.error.URLError as e:
        # Backend unreachable (down / restarting / DNS). Report as a failed attempt
        # (status 0) so the roster sweep records it and CONTINUES — a single dead
        # backend must never abort the whole run. The Release persists; the next
        # sweep resends (the backend skips only already-'ok' submissions).
        return 0, {"error": f"backend unreachable: {e.reason}"}


# ---- orchestration ----------------------------------------------------------
def teacher_grant_todo(classroom, roster_names, slugs, org_repos, already):
    """Pure set logic: the student repos that should be shared to the teacher team but
    aren't yet. Exact `<classroom>-<slug>-<user>` names (never a prefix match, so
    `secops-tashpaz` can't bleed into `secops-tashpaz-beer-sheva`), intersected with the
    repos that actually exist, minus what the team already has.

    Case-INSENSITIVE: `gh student accept` lowercases the repo name, but the team API
    returns the roster login in display case (`opherShur`) — so we must match on
    lowercase, or a mixed-case student is silently skipped. Returns lowercase names; the
    repo API resolves those case-insensitively for the grant."""
    expected = {f"{classroom}-{s}-{u}".lower() for u in roster_names for s in slugs}
    have = {r.lower() for r in org_repos}
    granted = {r.lower() for r in already}
    return sorted((expected & have) - granted)


def grant_teacher_access(org, classroom, roster_names, slugs, org_repos, admin_token):
    """Silently grant the `classroom50-<classroom>-teacher` team READ (pull) on each
    existing student repo, so teachers automatically SEE student work — no per-repo
    invite and no review-request spam (team grants are silent; we add no CODEOWNERS).
    `gh student accept` shares the repo with the student only, so this sweep step is what
    keeps teacher access current as students accept. Idempotent and cheap in steady state:
    reads the team's repos, intersects with the org's repos (`org_repos`, listed once per
    run by the caller), then grants only the diff.

    Needs an admin-scoped token (Administration: write / org owner) — kept OFF the hostile
    runner; this runs in the trusted sweep. Absent -> caller skips."""
    team = f"classroom50-{classroom}-teacher"
    try:
        already = {r["name"] for r in _gh_paged(f"/orgs/{org}/teams/{team}/repos", admin_token)}
    except urllib.error.HTTPError as e:
        if e.code == 404:
            print(f"::warning::no teacher team {team}; skipping teacher grants")
            return 0
        raise
    granted = 0
    for repo in teacher_grant_todo(classroom, roster_names, slugs, org_repos, already):
        req = urllib.request.Request(
            f"{GH_API}/orgs/{org}/teams/{team}/repos/{org}/{repo}",
            data=json.dumps({"permission": "pull"}).encode(), method="PUT",
            headers=_headers(admin_token))
        try:
            with _urlopen_retry(req, timeout=30):
                granted += 1
        except urllib.error.HTTPError as e:
            print(f"::warning::teacher-grant {repo} failed ({e.code})")
    if granted:
        print(f"  teacher team {team}: +{granted} repo(s) (read)")
    return granted


def sync_classroom(root, org, classroom, api_base, key, token, org_repos, cutoff=None,
                   dry_run=False, reconcile=False, admin_token=None):
    """`org_repos`: {lowercase repo name: repo dict} from the once-per-run org listing.
    `cutoff`: lookback start (None = full sweep, nothing skipped)."""
    t0 = time.monotonic()
    mode = "full" if cutoff is None else f"lookback={LOOKBACK_H}h"
    roster_names = team_members(org, classroom, token)   # the secret team = the roster
    roster = {m.lower() for m in roster_names}
    slugs = assignment_slugs(root, classroom)
    # Keep teachers' read access current (best-effort — never let it block grade sync).
    if admin_token and not dry_run:
        try:
            grant_teacher_access(org, classroom, roster_names, slugs, org_repos, admin_token)
        except Exception as e:  # noqa: BLE001
            print(f"::warning::{classroom}: teacher-access grant failed: {type(e).__name__}: {e}")
    ok = fail = gaps = unbound = visited = posts = 0
    stats = {}
    # Iterate the roster × assignments, but only touch repos in the org listing (exact,
    # case-insensitive names: `gh student accept` lowercases, the team API does not). A
    # group assignment's repo lives under the founder only; a teammate's own name isn't
    # in the listing — they're credited when we process the founder's repo, via
    # credited_logins (owner + rostered collabs).
    for user in roster_names:
        for slug in slugs:
            repo = f"{classroom}-{slug}-{user}"
            info = org_repos.get(repo.lower())
            if info is None:
                continue
            repo = info.get("name") or repo
            if cutoff is not None:
                pushed = _ts(info.get("pushed_at"))
                if pushed is not None and pushed < cutoff:
                    continue
            visited += 1
            stats["saw_release"] = False
            for result in repo_results(org, repo, token, cutoff, stats):
                for login in credited_logins(org, repo, result, roster, token):
                    payload = to_payload(result, login=login)
                    tag = payload["release_tag"]
                    if dry_run:
                        print(f"  DRY {classroom}/{slug} {login} {tag}")
                        ok += 1
                        continue
                    status, body = submit(api_base, classroom, payload, key)
                    posts += 1
                    body = body or {}
                    line = f"{classroom}/{slug} {login} {tag} -> {status} {body.get('status')}"
                    if status == 200:
                        ok += 1
                        print(f"  ok  {line}")
                    elif is_unbound(status, body):
                        # The student hasn't linked GitHub to Codo yet: a teacher chore
                        # (send the bind link), not an outage. Warn, but keep the run
                        # green so a red run always means something is broken.
                        unbound += 1
                        print(f"::warning::{line}: {body.get('error')} (send the bind link)")
                    else:
                        fail += 1
                        # Say WHY (e.g. "'x' is not bound to a Codo account"); the
                        # error replies carry no 'status', so this used to print None.
                        print(f"::warning::{line}: {body.get('error')}")
            # Reconcile (always a full sweep): a repo that exists but has no submit/*
            # release is an accepted-but-never-graded gap (a push that never
            # triggered/finished the grade job). Invisible otherwise — surface it.
            if reconcile and not stats["saw_release"]:
                gaps += 1
                print(f"::warning::GAP {classroom}/{slug} {user}: repo exists, no submit/* "
                      f"release (accepted but never graded)")
    tail = f", {gaps} ungraded gap(s)" if reconcile else ""
    if unbound:
        tail += f", {unbound} not bound (warning)"
    print(f"{classroom}: {ok} submitted, {fail} failed{tail} "
          f"({len(roster_names)} students x {len(slugs)} assignments) "
          f"mode={mode} visited={visited} old_skipped={stats.get('old_skipped', 0)} "
          f"posts={posts} elapsed={time.monotonic() - t0:.1f}s", flush=True)
    return ok, fail


def decide_mode(token, repo, run_id, now, requested=False, daily=False, reconcile=False):
    """-> (full, reason). First match wins: requested, schedule (the daily cron),
    reconcile, no-previous-run, lookup-failed, stale; else lookback ("recent").
    "Previous run" = the newest COMPLETED run of this workflow other than this one,
    whatever its conclusion (nearly every run ends `failure` on failed rows)."""
    if requested:
        return True, "requested"
    if daily:
        return True, "schedule"
    if reconcile:
        return True, "reconcile"
    try:
        runs = _gh_paged_runs(f"/repos/{repo}/actions/workflows/{WORKFLOW_FILE}/runs"
                              f"?status=completed", token)
    except (urllib.error.HTTPError, urllib.error.URLError, ValueError) as e:
        print(f"::warning::couldn't look up the previous {WORKFLOW_FILE} run "
              f"({type(e).__name__}: {e}); doing a full sweep")
        return True, "lookup-failed"
    prev = [r for r in runs
            if r.get("path") == WORKFLOW_PATH and str(r.get("id")) != str(run_id)
            and r.get("status", "completed") == "completed"]
    started = [t for t in (_ts(r.get("run_started_at") or r.get("created_at")) for r in prev) if t]
    if not started:
        return True, "no-previous-run"
    if now - max(started) > timedelta(hours=STALE_H):
        return True, "stale"
    return False, "recent"


def _gh_paged_runs(path, token):
    """One page (newest 100) of workflow runs: the previous run is always among them."""
    sep = "&" if "?" in path else "?"
    return json.loads(_gh(path + f"{sep}per_page=100", token).decode()).get("workflow_runs") or []


def org_repo_map(org, token):
    """{lowercase name: repo} for every repo in the org, listed once per run (all pages)."""
    return {r["name"].lower(): r for r in _gh_paged(f"/orgs/{org}/repos?type=all", token)}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    org = os.environ.get("GITHUB_REPOSITORY_OWNER") or os.environ.get("ORG")
    api_base = os.environ.get("CODO_API_BASE")
    key = os.environ.get("CODO_COLLECTOR_KEY")
    token = os.environ.get("GH_TOKEN")
    # Optional admin-scoped token (Administration: write) for the teacher-access grant.
    # Absent -> the grant step is skipped and grade sync runs exactly as before.
    admin_token = os.environ.get("GH_TEACHER_ADMIN_TOKEN")
    dry = os.environ.get("DRY_RUN") == "1"
    reconcile = os.environ.get("RECONCILE") == "1"
    need = [k for k, v in [("ORG/GITHUB_REPOSITORY_OWNER", org), ("GH_TOKEN", token),
                           ("CODO_API_BASE", api_base if not dry else "x"),
                           ("CODO_COLLECTOR_KEY", key if not dry else "x")] if not v]
    if need:
        print(f"::error::missing required env: {', '.join(need)}")
        return 1
    root = pathlib.Path(argv[0]) if argv else pathlib.Path.cwd()
    now = datetime.now(timezone.utc)
    full, reason = decide_mode(token, os.environ.get("GITHUB_REPOSITORY", ""),
                               os.environ.get("GITHUB_RUN_ID", ""), now,
                               requested=os.environ.get("FULL_SWEEP") == "1",
                               daily=os.environ.get("DAILY_SWEEP") == "1", reconcile=reconcile)
    cutoff = None if full else now - timedelta(hours=LOOKBACK_H)
    print(f"codo-sync: mode={'full' if full else f'lookback={LOOKBACK_H}h'} reason={reason}",
          flush=True)
    try:
        org_repos = org_repo_map(org, token)
    except (urllib.error.HTTPError, urllib.error.URLError) as e:
        print(f"::error::org repo list failed: {type(e).__name__}: {e}")
        return 1
    if not org_repos:
        print("::error::org repo list is empty; refusing to sweep (would look like nobody accepted)")
        return 1
    only = (os.environ.get("CLASSROOM_FILTER") or "").strip()
    classrooms = [only] if only else sorted(p.parent.name for p in root.glob("*/assignments.json"))
    total_ok = total_fail = 0
    hard_fail = 0
    for c in classrooms:
        # Isolate classrooms: a hard failure in one (e.g. a team read that 5xxs past
        # all retries) is reported and skipped, never allowed to abort the rest.
        try:
            ok, fail = sync_classroom(root, org, c, api_base, key, token, org_repos, cutoff,
                                      dry_run=dry, reconcile=reconcile, admin_token=admin_token)
        except Exception as e:  # noqa: BLE001
            hard_fail += 1
            print(f"::error::classroom {c!r} sync aborted: {type(e).__name__}: {e}")
            continue
        total_ok += ok
        total_fail += fail
    print(f"\ncodo-sync: {total_ok} submitted, {total_fail} failed "
          f"across {len(classrooms)} classroom(s) github_calls={_gh_calls}"
          + (f"; {hard_fail} classroom(s) aborted" if hard_fail else ""), flush=True)
    # On a hard failure, attribute it: was GitHub degraded, or is it us? (2026-08-17
    # lesson — a partial GitHub incident was misread as our egress problem for ~90 min.)
    if hard_fail:
        try:
            import github_health
            github_health.main(["--quiet"])
        except Exception:  # noqa: BLE001 - diagnostics must never mask the real failure
            pass
    return 1 if (total_fail or hard_fail) else 0


if __name__ == "__main__":
    sys.exit(main())
