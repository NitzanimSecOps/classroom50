"""Tests for codo_sync.py — result.json -> payload, and the team+release walk
(GitHub + backend stubbed). Run: python .github/scripts/test_codo_sync.py
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import codo_sync  # noqa: E402

RESULT = {  # a real classroom50 result.json (the live demo grade)
    "schema": "classroom50/result/v1", "classroom": "demo", "assignment": "smoke",
    "owner": "opherul", "submission": "submit/2026-08-16T08-39-48Z-ec48f2d",
    "commit": "https://github.com/NitzanimSecOps/demo-smoke-opherul/commit/ec48f2dd66cecf6b77310d58c33c1bb3ff8139cc",
    "datetime": "2026-08-16T08:39:34Z", "score": 2, "max-score": 2,
    "tests": [{"test-name": "solution.py exists", "passed": True, "score": 1},
              {"test-name": "says hello", "passed": True, "score": 1}],
}


def _repos(*names):
    return {n.lower(): {"name": n, "pushed_at": "2026-12-01T00:00:00Z"} for n in names}


ORG_REPOS = _repos("demo-smoke-opherul", "demo-groupex-founder")


def test_to_payload_maps_result():
    p = codo_sync.to_payload(RESULT)
    assert p["github_login"] == "opherul" and p["slug"] == "smoke"
    assert p["release_tag"] == "submit/2026-08-16T08-39-48Z-ec48f2d"
    assert p["result"]["graded_sha"] == "ec48f2dd66cecf6b77310d58c33c1bb3ff8139cc"
    assert p["result"]["committed_time"] == "2026-08-16T08:39:34Z"
    assert p["result"]["tests"] == [{"name": "solution.py exists", "passed": True, "score": 1},
                                    {"name": "says hello", "passed": True, "score": 1}]


def test_sync_classroom_walks_team_and_releases():
    calls = []
    saved = (codo_sync.team_members, codo_sync.repo_results,
             codo_sync.assignment_slugs, codo_sync.submit)
    codo_sync.team_members = lambda org, classroom, token: ["opherul"]
    codo_sync.assignment_slugs = lambda root, classroom: ["smoke"]
    codo_sync.repo_results = lambda org, repo, token, *a: (iter([RESULT]) if repo == "demo-smoke-opherul" else iter([]))
    codo_sync.submit = lambda api, cid, payload, key: (calls.append((cid, payload)), (200, {"status": "ok"}))[1]
    try:
        ok, fail = codo_sync.sync_classroom(".", "NitzanimSecOps", "demo", "https://b", "k", "tok", ORG_REPOS)
        assert ok == 1 and fail == 0 and len(calls) == 1, (ok, fail, calls)
        cid, payload = calls[0]
        assert cid == "demo" and payload["github_login"] == "opherul" and payload["slug"] == "smoke"
    finally:
        (codo_sync.team_members, codo_sync.repo_results,
         codo_sync.assignment_slugs, codo_sync.submit) = saved


def test_dry_run_skips_submit():
    saved = (codo_sync.team_members, codo_sync.repo_results,
             codo_sync.assignment_slugs, codo_sync.submit)
    codo_sync.team_members = lambda org, classroom, token: ["opherul"]
    codo_sync.assignment_slugs = lambda root, classroom: ["smoke"]
    codo_sync.repo_results = lambda org, repo, token, *a: iter([RESULT])
    hit = []
    codo_sync.submit = lambda *a, **k: hit.append(1)  # must NOT be called
    try:
        ok, fail = codo_sync.sync_classroom(".", "org", "demo", None, None, "tok", ORG_REPOS, dry_run=True)
        assert ok == 1 and fail == 0 and hit == []
    finally:
        (codo_sync.team_members, codo_sync.repo_results,
         codo_sync.assignment_slugs, codo_sync.submit) = saved


def test_group_credits_owner_and_rostered_collaborators():
    group = {**RESULT, "assignment": "groupex", "assignment_type": "group", "owner": "founder",
             "submission": "submit/2026-08-16T10-00-00Z-abc1234"}
    saved = (codo_sync.team_members, codo_sync.repo_results, codo_sync.assignment_slugs,
             codo_sync.repo_collaborators, codo_sync.submit)
    codo_sync.team_members = lambda o, c, t: ["founder", "alice", "bob"]          # the roster
    codo_sync.assignment_slugs = lambda r, c: ["groupex"]
    codo_sync.repo_results = lambda o, repo, t, *a: (iter([group]) if repo == "demo-groupex-founder" else iter([]))
    codo_sync.repo_collaborators = lambda o, repo, t: ["founder", "alice", "charlie"]  # charlie: not rostered
    submitted = []
    codo_sync.submit = lambda api, cid, p, key: (submitted.append(p["github_login"]), (200, {"status": "ok"}))[1]
    try:
        ok, fail = codo_sync.sync_classroom(".", "NitzanimSecOps", "demo", "https://b", "k", "tok", ORG_REPOS)
        # founder (owner) + alice (rostered collaborator); NOT charlie (not rostered),
        # NOT bob (rostered but not a collaborator on this repo).
        assert ok == 2 and fail == 0, (ok, fail, submitted)
        assert set(submitted) == {"founder", "alice"}, submitted
    finally:
        (codo_sync.team_members, codo_sync.repo_results, codo_sync.assignment_slugs,
         codo_sync.repo_collaborators, codo_sync.submit) = saved


def test_submit_survives_backend_down():
    # A down/unreachable backend (URLError) must NOT propagate: submit() reports
    # status 0 so the sweep records a failure and continues.
    import urllib.error
    import urllib.request
    saved = urllib.request.urlopen

    def boom(*a, **k):
        raise urllib.error.URLError("Connection refused")

    urllib.request.urlopen = boom
    try:
        status, body = codo_sync.submit("http://localhost:59999", "demo", {"x": 1}, "k")
        assert status == 0, status
        assert "unreachable" in (body or {}).get("error", ""), body
    finally:
        urllib.request.urlopen = saved


def _http_error(code, text):
    import io
    import urllib.error
    return urllib.error.HTTPError("https://b", code, "x", {}, io.BytesIO(text.encode()))


def test_submit_non_json_error_body_is_a_failed_row():
    # Azure's plain-text 503 must come back as (503, {"error": ...}), not raise
    # JSONDecodeError and abort the classroom (run 46938473348, 2026-12-02).
    import urllib.request
    saved = urllib.request.urlopen

    def boom(*a, **k):
        raise _http_error(503, "The service is unavailable.")

    urllib.request.urlopen = boom
    try:
        status, body = codo_sync.submit("https://b", "demo", {"x": 1}, "k")
        assert status == 503, status
        assert body == {"error": "The service is unavailable."}, body
    finally:
        urllib.request.urlopen = saved


def test_submit_json_error_body_kept():
    import urllib.request
    saved = urllib.request.urlopen

    def boom(*a, **k):
        raise _http_error(404, '{"error": "\'liamzis\' is not bound to a Codo account"}')

    urllib.request.urlopen = boom
    try:
        status, body = codo_sync.submit("https://b", "demo", {"x": 1}, "k")
        assert status == 404 and "not bound" in body["error"], (status, body)
    finally:
        urllib.request.urlopen = saved


def _sync_with_reply(status, body):
    """One student, one release, `submit` answers (status, body). -> (ok, fail, stdout)."""
    import contextlib
    import io
    saved = (codo_sync.team_members, codo_sync.repo_results,
             codo_sync.assignment_slugs, codo_sync.submit)
    codo_sync.team_members = lambda o, c, t: ["opherul"]
    codo_sync.assignment_slugs = lambda r, c: ["smoke"]
    codo_sync.repo_results = lambda o, repo, t, *a: (iter([RESULT]) if repo == "demo-smoke-opherul" else iter([]))
    codo_sync.submit = lambda *a, **k: (status, body)
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            ok, fail = codo_sync.sync_classroom(".", "NitzanimSecOps", "demo", "https://b", "k", "tok", ORG_REPOS)
    finally:
        (codo_sync.team_members, codo_sync.repo_results,
         codo_sync.assignment_slugs, codo_sync.submit) = saved
    return ok, fail, out.getvalue()


def test_sync_not_bound_is_a_warning_not_a_failure():
    # An unbound student is a teacher chore, not an outage: warn with the reason and
    # count it separately, but don't add to `fail` (which turns the run red).
    ok, fail, out = _sync_with_reply(404, {"error": "'opherul' is not bound to a Codo account"})
    assert (ok, fail) == (0, 0), (ok, fail)
    assert "::warning::" in out and "'opherul' is not bound to a Codo account" in out, out
    assert "1 not bound (warning)" in out, out


def test_sync_other_404_still_fails_and_names_error():
    ok, fail, out = _sync_with_reply(404, {"error": "no task mapping for slug 'smoke' in classroom 'demo'"})
    assert (ok, fail) == (0, 1), (ok, fail)
    assert "-> 404 None: no task mapping" in out, out
    assert "not bound" not in out, out


def test_sync_counts_failed_submit_and_continues():
    # A non-200 submit (e.g. backend down -> 0) is counted as failed; the sweep does
    # not crash and returns normally.
    saved = (codo_sync.team_members, codo_sync.repo_results,
             codo_sync.assignment_slugs, codo_sync.submit)
    codo_sync.team_members = lambda o, c, t: ["opherul"]
    codo_sync.assignment_slugs = lambda r, c: ["smoke"]
    codo_sync.repo_results = lambda o, repo, t, *a: (iter([RESULT]) if repo == "demo-smoke-opherul" else iter([]))
    codo_sync.submit = lambda *a, **k: (0, {"error": "backend unreachable: refused"})
    try:
        ok, fail = codo_sync.sync_classroom(".", "NitzanimSecOps", "demo", "https://b", "k", "tok", ORG_REPOS)
        assert ok == 0 and fail == 1, (ok, fail)
    finally:
        (codo_sync.team_members, codo_sync.repo_results,
         codo_sync.assignment_slugs, codo_sync.submit) = saved


def test_reconcile_flags_accepted_but_ungraded():
    # A repo in the org listing with no submit/* release is an invisible gap: reconcile
    # flags it from the listing alone (no per-repo existence call), submitting nothing.
    import contextlib
    import io
    saved = (codo_sync.team_members, codo_sync.repo_results,
             codo_sync.assignment_slugs, codo_sync.submit)
    codo_sync.team_members = lambda o, c, t: ["opherul", "ghost"]
    codo_sync.assignment_slugs = lambda r, c: ["smoke"]
    codo_sync.repo_results = lambda o, repo, t, *a: iter([])       # never graded
    hit = []
    codo_sync.submit = lambda *a, **k: hit.append(1)          # must NOT be called
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            ok, fail = codo_sync.sync_classroom(".", "NitzanimSecOps", "demo", "https://b",
                                                "k", "tok", ORG_REPOS, reconcile=True)
        assert ok == 0 and fail == 0 and hit == []
        # `ghost` has no repo in the listing: not a gap (never accepted)
        assert out.getvalue().count("GAP demo/smoke") == 1 and "GAP demo/smoke opherul" in out.getvalue()
    finally:
        (codo_sync.team_members, codo_sync.repo_results,
         codo_sync.assignment_slugs, codo_sync.submit) = saved


def test_only_listed_repos_are_visited():
    # A roster x slug name that isn't in the org listing must never be requested.
    saved = (codo_sync.team_members, codo_sync.repo_results, codo_sync.assignment_slugs)
    codo_sync.team_members = lambda o, c, t: ["opherul", "ghost"]
    codo_sync.assignment_slugs = lambda r, c: ["smoke", "retired"]
    seen = []
    codo_sync.repo_results = lambda o, repo, t, *a: (seen.append(repo), iter([]))[1]
    try:
        codo_sync.sync_classroom(".", "org", "demo", "https://b", "k", "tok",
                                 _repos("Demo-Smoke-OpherUL", "demo-retired-x"))
        assert seen == ["Demo-Smoke-OpherUL"], seen     # case-insensitive, exact names only
    finally:
        codo_sync.team_members, codo_sync.repo_results, codo_sync.assignment_slugs = saved


def test_lookback_skips_inactive_repos():
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    old = (now - timedelta(hours=100)).strftime("%Y-%m-%dT%H:%M:%SZ")
    repos = {"demo-smoke-opherul": {"name": "demo-smoke-opherul", "pushed_at": old}}
    saved = (codo_sync.team_members, codo_sync.repo_results, codo_sync.assignment_slugs)
    codo_sync.team_members = lambda o, c, t: ["opherul"]
    codo_sync.assignment_slugs = lambda r, c: ["smoke"]
    seen = []
    codo_sync.repo_results = lambda o, repo, t, *a: (seen.append(repo), iter([]))[1]
    try:
        cutoff = now - timedelta(hours=72)
        codo_sync.sync_classroom(".", "org", "demo", "https://b", "k", "tok", repos, cutoff)
        assert seen == [], seen
        codo_sync.sync_classroom(".", "org", "demo", "https://b", "k", "tok", repos, None)
        assert seen == ["demo-smoke-opherul"], seen     # full sweep: nothing skipped
    finally:
        codo_sync.team_members, codo_sync.repo_results, codo_sync.assignment_slugs = saved


def test_repo_results_skips_old_published_releases():
    # The age filter uses published_at (never created_at); old ones are counted, not read.
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)

    def iso(h):
        return (now - timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rels = [
        {"tag_name": "submit/new", "created_at": iso(500), "published_at": iso(1),
         "assets": [{"name": "result.json", "id": 1}]},
        {"tag_name": "submit/old", "created_at": iso(1), "published_at": iso(100),
         "assets": [{"name": "result.json", "id": 2}]},
        {"tag_name": "submit/nodate", "published_at": None,
         "assets": [{"name": "result.json", "id": 3}]},
        {"tag_name": "submit-final", "published_at": iso(1),
         "assets": [{"name": "result.json", "id": 4}]},
    ]
    saved = (codo_sync._gh_paged, codo_sync._gh)
    fetched = []
    codo_sync._gh_paged = lambda path, token: rels
    codo_sync._gh = lambda path, token, accept="": (fetched.append(path.rsplit("/", 1)[1]), b"{}")[1]
    stats = {}
    try:
        got = list(codo_sync.repo_results("org", "r", "tok", now - timedelta(hours=72), stats))
        assert len(got) == 2 and fetched == ["1", "3"], (got, fetched)
        assert stats["old_skipped"] == 1 and stats["saw_release"], stats
        fetched.clear()
        list(codo_sync.repo_results("org", "r", "tok", None, {}))
        assert fetched == ["1", "2", "3"], fetched
    finally:
        codo_sync._gh_paged, codo_sync._gh = saved


def _runs(*specs):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    return now, [{"id": i, "path": path, "status": "completed", "conclusion": "failure",
                  "run_started_at": (now - timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")}
                 for i, path, h in specs]


def test_decide_mode():
    import urllib.error
    P, OTHER = codo_sync.WORKFLOW_PATH, ".github/workflows/publish-pages.yaml"
    saved = codo_sync._gh_paged_runs
    try:
        # explicit triggers win without any lookup
        codo_sync._gh_paged_runs = lambda *a: (_ for _ in ()).throw(AssertionError("no lookup"))
        now, _ = _runs()
        assert codo_sync.decide_mode("t", "o/r", "9", now, requested=True) == (True, "requested")
        assert codo_sync.decide_mode("t", "o/r", "9", now, daily=True) == (True, "schedule")
        assert codo_sync.decide_mode("t", "o/r", "9", now, reconcile=True) == (True, "reconcile")
        # previous run: any conclusion counts; this run and other workflows don't
        now, runs = _runs((1, P, 60), (9, P, 0), (3, OTHER, 1))
        codo_sync._gh_paged_runs = lambda *a: runs
        assert codo_sync.decide_mode("t", "o/r", "9", now) == (False, "recent")
        now, runs = _runs((1, P, 70))
        codo_sync._gh_paged_runs = lambda *a: runs
        assert codo_sync.decide_mode("t", "o/r", "9", now) == (True, "stale")
        now, runs = _runs((9, P, 0), (3, OTHER, 1))
        codo_sync._gh_paged_runs = lambda *a: runs
        assert codo_sync.decide_mode("t", "o/r", "9", now) == (True, "no-previous-run")
        codo_sync._gh_paged_runs = lambda *a: (_ for _ in ()).throw(_http_error(403, "{}"))
        assert codo_sync.decide_mode("t", "o/r", "9", now) == (True, "lookup-failed")
    finally:
        codo_sync._gh_paged_runs = saved


def test_teacher_grant_todo():
    # roster login is mixed-case (opherShur); the repo is lowercased by gh student accept
    roster, slugs = ["AliceB", "bob"], ["1-1-0-7-hive", "2-2-1-1-sos"]
    org_repos = ["demo-1-1-0-7-hive-aliceb", "demo-2-2-1-1-sos-bob",
                 "demo-beer-sheva-1-1-0-7-hive-aliceb",  # DIFFERENT classroom (prefix)
                 "unrelated"]
    already = ["demo-1-1-0-7-hive-aliceb"]               # team already has this one
    todo = codo_sync.teacher_grant_todo("demo", roster, slugs, org_repos, already)
    # AliceB's hive matched despite case; only bob's not-yet-granted repo remains;
    # the beer-sheva prefix repo never bleeds in
    assert todo == ["demo-2-2-1-1-sos-bob"], todo


def test_grant_teacher_access_grants_only_diff():
    saved = (codo_sync._gh_paged, codo_sync._urlopen_retry)
    puts = []

    def fake_paged(path, token):
        if path.endswith("/repos") and "/teams/" in path:
            return [{"name": "demo-1-1-0-7-hive-alice"}]           # already granted
        return []

    class _R:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    codo_sync._gh_paged = fake_paged
    codo_sync._urlopen_retry = lambda req, timeout=0: (puts.append(req.full_url), _R())[1]
    try:
        n = codo_sync.grant_teacher_access(
            "org", "demo", ["alice", "bob"], ["1-1-0-7-hive", "2-2-1-1-sos"],
            {"demo-1-1-0-7-hive-alice", "demo-2-2-1-1-sos-bob"}, "admintok")
        assert n == 1, n
        assert len(puts) == 1 and puts[0].endswith(
            "/orgs/org/teams/classroom50-demo-teacher/repos/org/demo-2-2-1-1-sos-bob"), puts
    finally:
        codo_sync._gh_paged, codo_sync._urlopen_retry = saved


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"  ok   {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"  FAIL {t.__name__}: {e or 'assertion failed'}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  ERR  {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
