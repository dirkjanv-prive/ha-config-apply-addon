import json
import os
import pathlib
import subprocess
import threading
from types import SimpleNamespace

import pytest
import websocket

import run

TOKEN = "ghp_SECRETTOKEN123"
SUP = "sup-secret-456"


def cp(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


@pytest.fixture
def settings(tmp_path):
    s = run.Settings(
        repo="owner/repo", supervisor_token=SUP, gh_token=TOKEN,
        status_entity="input_text.status", apply_button="input_button.apply",
        export_main_button="input_button.main", export_branch_button="input_button.branch",
        repo_dir=tmp_path / "repo", sha_file=tmp_path / "last_sha")
    s.repo_dir.mkdir()
    run.configure(s)
    return s


@pytest.fixture
def rest(monkeypatch):
    calls = []
    monkeypatch.setattr(run, "core_rest",
                        lambda path, method="GET", body=None: calls.append((path, body)))
    return calls


def statuses(rest):
    return [b["value"] for p, b in rest if p == "/services/input_text/set_value"]


# ---- import / options ------------------------------------------------------
def test_import_has_no_side_effects():
    assert run._SETTINGS is None or isinstance(run._SETTINGS, run.Settings)


def test_settings_from_options_defaults():
    s = run.Settings.from_options(
        {"github_repo": "a/b", "button_entity": "input_button.x", "git_email": ""}, "t")
    assert s.ref == "main" and s.notify_service == "" and s.export_main_button == ""
    assert s.git_email.endswith("noreply.github.com")


def test_load_options(tmp_path):
    p = tmp_path / "o.json"
    p.write_text('{"a": 1}')
    assert run.load_options(p) == {"a": 1}


def test_cfg_requires_configure(monkeypatch):
    monkeypatch.setattr(run, "_SETTINGS", None)
    with pytest.raises(RuntimeError):
        run.cfg()


# ---- scrubbing / git auth --------------------------------------------------
def test_scrub(settings):
    out = run.scrub(f"fail https://x-access-token:{TOKEN}@github.com/o/r {SUP}")
    assert TOKEN not in out and SUP not in out
    assert "https://***@github.com" in run.scrub("https://user:pw@github.com/x")


def test_repo_url_has_no_credentials(settings):
    assert run.repo_url() == "https://github.com/owner/repo.git"


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_askpass_helper_mode_and_content(settings):
    path = run.askpass_helper()
    assert (os.stat(path).st_mode & 0o777) == 0o700
    content = pathlib.Path(path).read_text()
    assert TOKEN not in content and "CONFIG_APPLY_GH_TOKEN" in content


def test_git_env_uses_askpass_and_no_prompt(settings, monkeypatch):
    monkeypatch.setattr(run, "askpass_helper", lambda: "/tmp/ask.sh")
    env = run.git_env()
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_ASKPASS"] == "/tmp/ask.sh"
    assert env["CONFIG_APPLY_GH_TOKEN"] == TOKEN


def test_git_env_without_token(settings, monkeypatch):
    monkeypatch.delenv("GIT_ASKPASS", raising=False)
    settings.gh_token = ""
    env = run.git_env()
    assert "GIT_ASKPASS" not in env and env["GIT_TERMINAL_PROMPT"] == "0"


def test_git_error_is_scrubbed(settings, monkeypatch):
    monkeypatch.setattr(run, "git_env", lambda: {})
    monkeypatch.setattr(
        run, "_run", lambda *a, **k: cp(1, "", f"fatal: https://u:{TOKEN}@github.com {TOKEN}"))
    with pytest.raises(RuntimeError) as ei:
        run.git("fetch")
    assert TOKEN not in str(ei.value)


def test_ensure_clone_existing_resets_url_without_creds(settings, monkeypatch):
    (settings.repo_dir / ".git").mkdir()
    calls = []
    monkeypatch.setattr(run, "git", lambda *a: calls.append(a) or "")
    run.ensure_clone()
    assert ("remote", "set-url", "origin", "https://github.com/owner/repo.git") in calls
    assert all(TOKEN not in " ".join(c) for c in calls)


def test_ensure_clone_fresh_clones_with_clean_url(tmp_path, settings, monkeypatch):
    settings.repo_dir = tmp_path / "new"
    seen = []
    monkeypatch.setattr(run, "git_env", lambda: {"GIT_TERMINAL_PROMPT": "0"})
    monkeypatch.setattr(run, "_run", lambda cmd, **k: seen.append((cmd, k)) or cp())
    monkeypatch.setattr(run, "git", lambda *a: "")
    run.ensure_clone()
    cmd, kw = seen[0]
    assert cmd[:2] == ["git", "clone"] and TOKEN not in " ".join(cmd)
    assert kw["env"]["GIT_TERMINAL_PROMPT"] == "0"


# ---- unmanaged / pruning ---------------------------------------------------
def test_prune_backups_keeps_newest_five(settings):
    b = settings.repo_dir / "backups"
    b.mkdir()
    for i in range(8):
        (b / f"dash-2026121{i}-101500.json").write_text("x")
    for i in range(3):
        (b / f"auto-2026121{i}-101500.json").write_text("x")
    (b / "README.txt").write_text("keep")
    (b / "snap-20261201-1000").mkdir()
    assert run.prune_backups() == 3
    left = sorted(p.name for p in b.iterdir())
    assert "dash-20261210-101500.json" not in left
    assert "dash-20261217-101500.json" in left
    assert len([n for n in left if n.startswith("auto")]) == 3
    assert "README.txt" in left and "snap-20261201-1000" in left
    assert run.prune_backups() == 0  # idempotent


def test_prune_backups_missing_dir(settings):
    assert run.prune_backups() == 0


# ---- rollback --------------------------------------------------------------
HELP_FULL = ("usage: apply_ha.py [--all] [--verify] [--report-unmanaged] "
             "[--rollback-last] [--rollback-on-mismatch]")
HELP_OLD = "usage: apply_ha.py [--all] [--changed-since X] [--verify]"


class FakeScript:
    """Fake apply_ha.py: maps an arg tuple (or '*') to a CompletedProcess."""

    def __init__(self, help_text=HELP_FULL, **responses):
        self.help_text = help_text
        self.responses = responses
        self.calls = []

    def __call__(self, name, *args):
        self.calls.append(args)
        if args == ("--help",):
            return cp(0, self.help_text)
        for key, resp in self.responses.items():
            flag = "--" + key.replace("_", "-")
            if flag in args:
                if isinstance(resp, Exception):
                    raise resp
                return resp
        return cp(0, "")

    def flags(self):
        return [a for call in self.calls for a in call]


def install(monkeypatch, **kw):
    fake = FakeScript(**kw)
    monkeypatch.setattr(run, "run_script", fake)
    return fake


# ---- rollback --------------------------------------------------------------
def test_rollback_unsupported(settings, monkeypatch):
    fake = install(monkeypatch, help_text=HELP_OLD)
    assert run.rollback_last() == run.ROLLBACK_UNSUPPORTED
    assert fake.calls == [("--help",)]


def test_rollback_ok_and_failed(settings, monkeypatch):
    install(monkeypatch, rollback_last=cp(0, "Rolling back"))
    assert run.rollback_last() == run.ROLLBACK_OK
    install(monkeypatch, rollback_last=cp(1, "No backups/last_run.json"))
    assert run.rollback_last() == run.ROLLBACK_FAILED


def test_rollback_exception_is_tolerated(settings, monkeypatch):
    install(monkeypatch, rollback_last=subprocess.TimeoutExpired("x", 1))
    assert run.rollback_last() == run.ROLLBACK_FAILED


# ---- unmanaged -------------------------------------------------------------
def test_parse_unmanaged_count_line():
    out = ("Unmanaged in HA (no file in desired/): 3\n  automation/a\n"
           "UNMANAGED_COUNT=3 (dashboards=1, automations=2, scripts=0)\n")
    assert run.parse_unmanaged(out) == 3
    assert run.parse_unmanaged("UNMANAGED_COUNT=0 (x=0)") == 0


def test_parse_unmanaged_count_wins_over_legacy():
    assert run.parse_unmanaged("UNMANAGED: 9\nUNMANAGED_COUNT=2 (x=2)\n") == 2


def test_report_unmanaged_uses_flag(settings, monkeypatch):
    fake = install(monkeypatch, report_unmanaged=cp(0, "UNMANAGED_COUNT=5 (a=5)"))
    assert run.report_unmanaged(HELP_FULL) == 5
    assert fake.calls == [("--report-unmanaged",)]


def test_report_unmanaged_falls_back(settings, monkeypatch):
    fake = install(monkeypatch)
    assert run.report_unmanaged(HELP_OLD, "UNMANAGED: 2\n") == 2
    assert fake.calls == []
    install(monkeypatch, report_unmanaged=cp(1, "", "err"))
    assert run.report_unmanaged(HELP_FULL, "UNMANAGED: 4") == 4


# ---- do_apply --------------------------------------------------------------
@pytest.fixture
def apply_env(settings, rest, monkeypatch):
    monkeypatch.setattr(run, "ensure_clone", lambda: None)
    monkeypatch.setattr(run, "clean_main", lambda: "abcdef1234567")
    monkeypatch.setattr(run, "prune_backups", lambda *a: 0)
    return settings


PROCESSED = "Applying: x\nProcessed 2 change(s).\n"


def test_apply_success_reports_unmanaged_and_notifies(apply_env, rest, monkeypatch):
    apply_env.notify_service = "notify.mobile_app_x"
    fake = install(monkeypatch, report_unmanaged=cp(0, "UNMANAGED_COUNT=2 (a=2)"))
    fake.responses = {"all": cp(0, PROCESSED), **fake.responses}
    run.do_apply()
    assert apply_env.sha_file.read_text() == "abcdef1234567"
    assert fake.calls[1] == ("--all", "--rollback-on-mismatch")
    assert fake.calls[-2:] == [("--verify",), ("--report-unmanaged",)]
    assert "Toegepast OK - abcdef1, 2 unmanaged" in statuses(rest)[-1]
    notif = [b for p, b in rest if p == "/services/notify/mobile_app_x"]
    assert len(notif) == 1
    assert "abcdef1" in notif[0]["message"] and "2 unmanaged" in notif[0]["message"]


def test_apply_changed_since(apply_env, monkeypatch):
    apply_env.scope = "changed"
    apply_env.sha_file.write_text("old123")
    fake = install(monkeypatch)
    run.do_apply()
    assert fake.calls[1] == ("--changed-since", "old123", "--rollback-on-mismatch")


def test_old_script_gets_no_new_flags(apply_env, monkeypatch):
    fake = install(monkeypatch, help_text=HELP_OLD)
    run.do_apply()
    assert "--rollback-on-mismatch" not in fake.flags()
    assert "--report-unmanaged" not in fake.flags()
    assert apply_env.sha_file.exists()


def test_no_notify_when_disabled(apply_env, rest, monkeypatch):
    install(monkeypatch)
    run.do_apply()
    assert not [p for p, _ in rest if p.startswith("/services/notify")]


def test_script_rolled_back_itself(apply_env, rest, monkeypatch):
    apply_env.scope = "all"
    apply_env.sha_file.write_text("old123")
    fake = install(monkeypatch, all=cp(1, PROCESSED + "Verify failed after apply: "
                                       "rolling back this run.\nRollback done (0 failure(s)).\n"))
    run.do_apply()
    assert "--rollback-last" not in fake.flags()  # no double rollback
    assert apply_env.sha_file.read_text() == "old123"
    assert "rollback uitgevoerd" in statuses(rest)[-1]


def test_script_rollback_with_failures(apply_env, rest, monkeypatch):
    install(monkeypatch, all=cp(1, "Rollback done (2 failure(s))."))
    run.do_apply()
    assert "rollback MISLUKT" in statuses(rest)[-1]


def test_apply_crash_midway_never_uses_stale_run_log(apply_env, rest, monkeypatch):
    fake = install(monkeypatch, all=cp(1, "Applying: x\nTraceback\nboom: bad yaml"))
    run.do_apply()
    assert "--rollback-last" not in fake.flags()
    assert not apply_env.sha_file.exists()
    assert "rollback overgeslagen" in statuses(rest)[-1]
    assert "boom: bad yaml" in statuses(rest)[-1]


def test_apply_failure_after_processing_uses_rollback_last(apply_env, rest, monkeypatch):
    fake = install(monkeypatch, all=cp(1, PROCESSED + "error"))
    run.do_apply()
    assert ("--rollback-last",) in fake.calls
    assert "rollback uitgevoerd" in statuses(rest)[-1]


def test_verify_failure_new_script_does_not_rollback(apply_env, rest, monkeypatch):
    apply_env.scope = "all"
    apply_env.sha_file.write_text("old123")
    fake = install(monkeypatch, all=cp(0, PROCESSED), verify=cp(1, "MISMATCH: a/b"))
    run.do_apply()
    assert "--rollback-last" not in fake.flags()
    assert apply_env.sha_file.read_text() == "old123"
    assert "FOUT" in statuses(rest)[-1] and "verify" in statuses(rest)[-1]


def test_verify_failure_old_script_rolls_back_last(apply_env, rest, monkeypatch):
    apply_env.scope = "all"
    apply_env.sha_file.write_text("old123")
    fake = install(monkeypatch, help_text=HELP_OLD + " [--rollback-last]",
                   all=cp(0, PROCESSED), verify=cp(1, "MISMATCH"))
    run.do_apply()
    assert ("--rollback-last",) in fake.calls
    assert apply_env.sha_file.read_text() == "old123"
    assert "rollback uitgevoerd" in statuses(rest)[-1]


def test_verify_failure_old_script_without_changes_skips_rollback(apply_env, rest, monkeypatch):
    fake = install(monkeypatch, help_text=HELP_OLD + " [--rollback-last]",
                   all=cp(0, "No dashboard/automation/script changes."),
                   verify=cp(1, "MISMATCH"))
    run.do_apply()
    assert "--rollback-last" not in fake.flags()


def test_apply_failure_without_rollback_support(apply_env, rest, monkeypatch):
    install(monkeypatch, help_text=HELP_OLD, all=cp(1, PROCESSED + "boom"))
    run.do_apply()
    assert not apply_env.sha_file.exists()
    assert "rollback niet beschikbaar" in statuses(rest)[-1]


def test_apply_script_timeout(apply_env, rest, monkeypatch):
    fake = install(monkeypatch, all=subprocess.TimeoutExpired("apply", 1))
    run.do_apply()
    assert "--rollback-last" not in fake.flags()
    assert not apply_env.sha_file.exists()
    assert "FOUT (apply)" in statuses(rest)[-1]


def test_git_failure_before_apply_does_not_rollback(apply_env, rest, monkeypatch):
    def bad():
        raise RuntimeError("git fetch failed")

    monkeypatch.setattr(run, "clean_main", bad)
    fake = install(monkeypatch)
    run.do_apply()
    assert fake.calls == []
    assert "FOUT (apply)" in statuses(rest)[-1]


def test_apply_prunes_in_finally(apply_env, monkeypatch):
    pruned = []
    monkeypatch.setattr(run, "prune_backups", lambda *a: pruned.append(1))
    install(monkeypatch, all=cp(1, "x"))
    run.do_apply()
    assert pruned

# ---- exports ---------------------------------------------------------------
def test_export_main_pushes_and_records_sha(apply_env, rest, monkeypatch):
    gits = []

    def fake_git(*a):
        gits.append(a)
        return "deadbeefcafe" if a[0] == "rev-parse" else ("M x" if a[0] == "status" else "")

    monkeypatch.setattr(run, "git", fake_git)
    monkeypatch.setattr(run, "run_export", lambda: None)
    run.do_export_main()
    assert ("push", "origin", "HEAD:main") in gits
    assert apply_env.sha_file.read_text() == "deadbeefcafe"
    assert "Export naar main OK" in statuses(rest)[-1]


def test_export_no_changes(apply_env, rest, monkeypatch):
    monkeypatch.setattr(run, "git", lambda *a: "")
    monkeypatch.setattr(run, "run_export", lambda: None)
    run.do_export_main()
    assert "geen wijzigingen" in statuses(rest)[-1]
    assert not apply_env.sha_file.exists()


def test_export_branch_opens_pr(apply_env, rest, monkeypatch):
    gits = []
    monkeypatch.setattr(
        run, "git", lambda *a: gits.append(a) or ("M x" if a[0] == "status" else "abc1234"))
    monkeypatch.setattr(run, "run_export", lambda: None)
    monkeypatch.setattr(run, "gh_open_pr", lambda *a: "#7")
    run.do_export_branch()
    assert any(g[:2] == ("checkout", "-b") for g in gits)
    assert "#7" in statuses(rest)[-1]


def test_export_error_is_scrubbed(apply_env, rest, monkeypatch):
    def bad(*a):
        raise RuntimeError(f"push to https://x:{TOKEN}@github.com failed")

    monkeypatch.setattr(run, "git", bad)
    run.do_export_main()
    assert TOKEN not in statuses(rest)[-1]


# ---- dispatcher ------------------------------------------------------------
def test_dispatcher_dedupes_and_reports_busy(settings, rest):
    ran = []
    d = run.Dispatcher({"apply": lambda: ran.append("apply"),
                        "export_main": lambda: ran.append("export_main")})
    assert d.submit("apply") == "queued"
    assert d.submit("apply") == "dropped"
    assert any("Bezig, druk genegeerd" in s for s in statuses(rest))
    assert d.submit("export_main") == "queued_busy"
    assert d.process_one() and d.process_one()
    assert ran == ["apply", "export_main"]
    assert d.is_idle()


def test_press_while_running_is_dropped(settings, rest):
    d = run.Dispatcher({"apply": lambda: results.append(d.submit("apply"))})
    results = []
    d.submit("apply")
    d.process_one()
    assert results == ["dropped"]


def test_never_concurrent(settings, rest):
    active, peak = [0], [0]
    guard = threading.Lock()

    def work():
        with guard:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        threading.Event().wait(0.02)
        with guard:
            active[0] -= 1

    d1 = run.Dispatcher({"a": work})
    d2 = run.Dispatcher({"b": work})
    d1.submit("a")
    d2.submit("b")
    ts = [threading.Thread(target=d.process_one) for d in (d1, d2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert peak[0] == 1


def test_worker_survives_crash_and_stops(settings, rest):
    def crash():
        raise ValueError("x")

    ran = []
    d = run.Dispatcher({"a": crash, "b": lambda: ran.append(1)})
    d.submit("a")
    d.submit("b")
    d.stop()
    t = threading.Thread(target=d.run_worker)
    t.start()
    t.join(5)
    assert not t.is_alive() and ran == [1] and d.current is None


# ---- websocket reader ------------------------------------------------------
def event(ent, new=True):
    return json.dumps({"type": "event", "event": {"data": {
        "entity_id": ent, "new_state": {"state": "x"} if new else None}}})


class FakeWS:
    def __init__(self, items):
        self.items = list(items)
        self.sent = []

    def recv(self):
        it = self.items.pop(0)
        if isinstance(it, Exception):
            raise it
        return it

    def send(self, data):
        self.sent.append(json.loads(data))


def test_read_loop_routes_and_pings(settings, rest):
    ran = []
    d = run.Dispatcher({"apply": lambda: ran.append(1)})
    routes = run.build_routes(settings)
    ws = FakeWS([websocket.WebSocketTimeoutException(),
                 json.dumps({"type": "result"}),
                 event("input_button.other"),
                 event("input_button.apply", new=False),
                 event("input_button.apply"),
                 ConnectionError("gone")])
    with pytest.raises(ConnectionError):
        run.read_loop(ws, routes, d)
    assert ws.sent == [{"id": 2, "type": "ping"}]
    assert d.process_one(block=False)
    assert ran == [1]


def test_read_loop_stays_responsive_during_long_apply(settings, rest):
    started, release = threading.Event(), threading.Event()

    def slow():
        started.set()
        release.wait(5)

    d = run.Dispatcher({"apply": slow})
    t = threading.Thread(target=d.run_worker, daemon=True)
    t.start()
    routes = run.build_routes(settings)
    ws = FakeWS([event("input_button.apply")])
    ws.items += [ConnectionError("end")]
    with pytest.raises(ConnectionError):
        run.read_loop(ws, routes, d)
    assert started.wait(5)
    ws2 = FakeWS([event("input_button.apply"), ConnectionError("end")])
    with pytest.raises(ConnectionError):
        run.read_loop(ws2, routes, d)  # returns even though apply still runs
    assert any("genegeerd" in s for s in statuses(rest))
    release.set()
    d.stop()
    t.join(5)


def test_build_routes_optional_buttons(settings):
    settings.export_main_button = ""
    assert run.build_routes(settings) == {
        "input_button.apply": "apply", "input_button.branch": "export_branch"}


def test_notify_invalid_service(settings, rest):
    settings.notify_service = "nodot"
    run.notify("hi")
    assert rest == []


def test_notify_persistent_notification(settings, rest):
    settings.notify_service = "persistent_notification.create"
    run.notify(f"hi {TOKEN}")
    path, body = rest[0]
    assert path == "/services/persistent_notification/create"
    assert TOKEN not in body["message"]
