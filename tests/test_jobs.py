import json
import subprocess
import types

import httpx
import pytest
from kombu.exceptions import OperationalError

from elearn_mcp import jobs


@pytest.fixture
def eager():
    old = (jobs.app.conf.task_always_eager, jobs.app.conf.task_eager_propagates)
    jobs.app.conf.task_always_eager = True
    jobs.app.conf.task_eager_propagates = True
    yield
    jobs.app.conf.task_always_eager, jobs.app.conf.task_eager_propagates = old


@pytest.fixture
def jobs_root(tmp_path, monkeypatch):
    root = tmp_path / "runs"
    root.mkdir()
    monkeypatch.setattr(jobs, "JOBS_ROOT", root)
    return root


def agent_output(result="done", is_error=False, duration_ms=1234, cost=0.5):
    return json.dumps(
        {"result": result, "is_error": is_error, "duration_ms": duration_ms, "total_cost_usd": cost}
    )


def fake_run(stdout, stderr="", returncode=0):
    def run(command, **kwargs):
        fake_run.last = (command, kwargs)
        return subprocess.CompletedProcess(command, returncode, stdout, stderr)

    return run


def test_agent_job_workdir_outside_root(jobs_root):
    with pytest.raises(ValueError, match="workdir must be inside"):
        jobs.agent_job("p", str(jobs_root.parent / "elsewhere"))


def test_agent_job_dotdot_trick(jobs_root):
    with pytest.raises(ValueError, match="workdir must be inside"):
        jobs.agent_job("p", str(jobs_root / ".." / "escape"))


def test_agent_job_good_run(jobs_root, monkeypatch):
    monkeypatch.setattr(jobs.subprocess, "run", fake_run(agent_output(), stderr="warn"))
    out = jobs.agent_job("p", str(jobs_root / "w1"))
    assert out["result"] == "done"
    assert out["is_error"] is False
    assert out["duration_s"] == 1.234
    assert out["cost_usd"] == 0.5
    assert out["workdir"] == str((jobs_root / "w1").resolve())
    command, kwargs = fake_run.last
    assert command[0] == "elearn-agent"
    assert command[1:] == ["-p", "--output-format", "json", "--max-turns", "60"]
    assert kwargs["cwd"] == (jobs_root / "w1").resolve()
    assert kwargs["input"] == "p"
    assert "ELEARN_AGENT_MODEL" not in kwargs["env"]
    assert kwargs["timeout"] == 1800
    task_id = jobs.agent_job.request.id or "local"
    assert (jobs_root / "w1" / ".jobs" / f"{task_id}.json").read_text() == agent_output()
    assert (jobs_root / "w1" / ".jobs" / f"{task_id}.err").read_text() == "warn"


def test_agent_job_agent_cmd_env(jobs_root, monkeypatch):
    monkeypatch.setenv("ELEARN_AGENT_CMD", "my-agent")
    monkeypatch.setattr(jobs.subprocess, "run", fake_run(agent_output()))
    jobs.agent_job("p", str(jobs_root / "w2"), model="other-model", max_turns=5)
    command, kwargs = fake_run.last
    assert command[0] == "my-agent"
    assert command[-1] == "5"
    assert kwargs["env"]["ELEARN_AGENT_MODEL"] == "other-model"


def test_agent_job_non_json_stdout_rc0_is_result(jobs_root, monkeypatch):
    monkeypatch.setattr(jobs.subprocess, "run", fake_run("not json", stderr="boom happened"))
    out = jobs.agent_job("p", str(jobs_root / "w3"))
    assert out["is_error"] is False
    assert out["result"] == "not json"


def test_agent_job_non_json_stdout_rc1_is_error(jobs_root, monkeypatch):
    monkeypatch.setattr(
        jobs.subprocess, "run", fake_run("not json", stderr="boom happened", returncode=1)
    )
    out = jobs.agent_job("p", str(jobs_root / "w3"))
    assert out["is_error"] is True
    assert out["result"] == "boom happened"


def test_agent_job_non_json_stdout_truncates_stderr(jobs_root, monkeypatch):
    monkeypatch.setattr(jobs.subprocess, "run", fake_run("x", stderr="e" * 1000, returncode=1))
    out = jobs.agent_job("p", str(jobs_root / "w3b"))
    assert out["result"] == "e" * 500


def test_agent_job_non_json_stdout_truncates_to_20000(jobs_root, monkeypatch):
    monkeypatch.setattr(jobs.subprocess, "run", fake_run("s" * 25000))
    out = jobs.agent_job("p", str(jobs_root / "w3c"))
    assert out["is_error"] is False
    assert out["result"] == "s" * 20000


def test_agent_job_nonzero_returncode_is_error(jobs_root, monkeypatch):
    monkeypatch.setattr(jobs.subprocess, "run", fake_run(agent_output(), returncode=1))
    out = jobs.agent_job("p", str(jobs_root / "w4"))
    assert out["is_error"] is True


def test_agent_job_timeout(jobs_root, monkeypatch):
    def run(command, **kwargs):
        raise subprocess.TimeoutExpired(command, 1800)

    monkeypatch.setattr(jobs.subprocess, "run", run)
    out = jobs.agent_job("p", str(jobs_root / "w5"))
    assert out["is_error"] is True
    assert out["result"] == "timed out after 1800 s"


def test_collect_results():
    parts = [{"is_error": False}, {"is_error": True}]
    assert jobs.collect_results(parts) == {"parts": parts, "ok": False}
    assert jobs.collect_results([{"is_error": False}])["ok"] is True


def test_fan_out_eager(jobs_root, eager, monkeypatch):
    monkeypatch.setattr(jobs.subprocess, "run", fake_run(agent_output(result="r1")))
    parts = [
        {"prompt": "p1", "workdir": str(jobs_root / "f1")},
        {"prompt": "p2", "workdir": str(jobs_root / "f2")},
    ]
    res = jobs.fan_out(parts)
    assert res.id
    out = res.result
    assert out["ok"] is True
    assert [p["workdir"] for p in out["parts"]] == sorted(
        [str((jobs_root / "f1").resolve()), str((jobs_root / "f2").resolve())]
    )


def test_fan_out_empty_parts():
    with pytest.raises(ValueError):
        jobs.fan_out([])


def fake_accounts(ids=("12345",)):
    return types.SimpleNamespace(ids=lambda: list(ids), run=lambda account, fn: fn(None))


def test_materials_job(jobs_root, monkeypatch, tmp_path):
    monkeypatch.setattr(jobs, "_accounts", lambda: fake_accounts())
    from elearn_mcp import materials, server

    monkeypatch.setattr(server, "MATERIALS_DIR", tmp_path / "materials")
    manifest = {"downloaded": 2, "skipped": 1, "errors": [], "files": [{"a": 1}, {"a": 2}]}

    def download_course(session, course_id, dest, extract=True):
        return manifest

    monkeypatch.setattr(materials, "download_course", download_course)
    out = jobs.materials_job("12345", 42)
    assert out == {
        "dir": str(tmp_path / "materials" / "12345" / "42"),
        "downloaded": 2,
        "skipped": 1,
        "errors": [],
        "files": 2,
    }


def test_materials_job_unknown_account(monkeypatch):
    monkeypatch.setattr(jobs, "_accounts", lambda: fake_accounts())
    with pytest.raises(ValueError, match="unknown student id"):
        jobs.materials_job("99999", 42)


def test_watch_round(jobs_root, monkeypatch):
    events = [{"kind": "new_assignment"}]
    seen = {}

    def run_once(accounts, state_path, channels):
        seen["accounts"] = accounts
        seen["state_path"] = state_path
        seen["channels"] = channels
        return events

    from elearn_mcp import watch

    monkeypatch.setattr(jobs, "_accounts", lambda: fake_accounts())
    monkeypatch.setattr(watch, "run_once", run_once)
    assert jobs.watch_round(["macos"]) == events
    assert seen["channels"] == ["macos"]
    assert seen["state_path"] == watch.STATE_PATH


def test_start_returns_id():
    task = types.SimpleNamespace(delay=lambda *a, **k: types.SimpleNamespace(id="abc"))
    assert jobs.start(task, 1, 2) == "abc"


def test_start_redis_down():
    def delay(*a, **k):
        raise OperationalError("connection refused")

    task = types.SimpleNamespace(delay=delay)
    with pytest.raises(jobs.JobsUnavailable, match="brew services start redis"):
        jobs.start(task)


def test_beat_schedule_env(monkeypatch):
    monkeypatch.setenv("ELEARN_WATCH_INTERVAL", "300")
    monkeypatch.setenv("ELEARN_WATCH_CHANNELS", "macos, telegram")
    schedule = jobs._beat_schedule()
    assert schedule["watch"]["task"] == "elearn.watch_round"
    assert schedule["watch"]["schedule"] == 300.0
    assert schedule["watch"]["kwargs"] == {"channels": ["macos", "telegram"]}


def test_beat_schedule_defaults():
    schedule = jobs._beat_schedule()
    assert schedule["watch"]["schedule"] == 900.0
    assert schedule["watch"]["kwargs"] == {"channels": ["macos"]}


def test_agent_job_json_without_result(jobs_root, monkeypatch):
    out_json = json.dumps({"is_error": True, "subtype": "error_max_turns"})
    monkeypatch.setattr(jobs.subprocess, "run", fake_run(out_json, returncode=1))
    out = jobs.agent_job("p", str(jobs_root / "w3"))
    assert out["is_error"] is True
    assert out["result"] == ""


def http_body(text="http answer"):
    return json.dumps({"choices": [{"message": {"role": "assistant", "content": text}}]})


def test_agent_job_http_success(jobs_root, monkeypatch, respx_mock):
    monkeypatch.setenv("ELEARN_WORKER_BACKEND", "http")
    monkeypatch.setenv("ELEARN_WORKER_BASE_URL", "https://api.example.com/v1/")
    monkeypatch.setenv("ELEARN_WORKER_MODEL", "env-model")
    monkeypatch.delenv("ELEARN_WORKER_API_KEY", raising=False)
    from elearn_mcp import notify

    monkeypatch.setattr(notify, "secret", lambda name: None)
    route = respx_mock.post("https://api.example.com/v1/chat/completions").mock(
        return_value=httpx.Response(200, text=http_body())
    )
    out = jobs.agent_job("p", str(jobs_root / "h1"))
    assert out["is_error"] is False
    assert out["result"] == "http answer"
    assert out["cost_usd"] is None
    assert out["duration_s"] >= 0
    assert (jobs_root / "h1" / "RESULT.md").read_text() == "http answer"
    task_id = jobs.agent_job.request.id or "local"
    assert (jobs_root / "h1" / ".jobs" / f"{task_id}.json").read_text() == http_body()
    request = route.calls.last.request
    assert "Authorization" not in request.headers
    sent = json.loads(request.content)
    assert sent["model"] == "env-model"
    assert sent["messages"][0] == {"role": "system", "content": jobs.WORKER_SYSTEM}
    assert sent["messages"][1] == {"role": "user", "content": "p"}


def test_agent_job_http_auth_header(jobs_root, monkeypatch, respx_mock):
    monkeypatch.setenv("ELEARN_WORKER_BACKEND", "http")
    monkeypatch.setenv("ELEARN_WORKER_BASE_URL", "https://api.example.com")
    monkeypatch.setenv("ELEARN_WORKER_MODEL", "m")
    from elearn_mcp import notify

    monkeypatch.setattr(notify, "secret", lambda name: "sekret-key")
    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=httpx.Response(200, text=http_body())
    )
    out = jobs.agent_job("p", str(jobs_root / "h2"))
    assert out["is_error"] is False
    request = route.calls.last.request
    assert request.headers["Authorization"] == "Bearer sekret-key"
    key = "sekret-key"
    assert key not in json.dumps(out)
    for f in (jobs_root / "h2").rglob("*"):
        if f.is_file():
            assert key not in f.read_text()


def test_agent_job_http_model_arg_beats_env(jobs_root, monkeypatch, respx_mock):
    monkeypatch.setenv("ELEARN_WORKER_BACKEND", "http")
    monkeypatch.setenv("ELEARN_WORKER_BASE_URL", "https://api.example.com")
    monkeypatch.setenv("ELEARN_WORKER_MODEL", "env-model")
    from elearn_mcp import notify

    monkeypatch.setattr(notify, "secret", lambda name: None)
    route = respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=httpx.Response(200, text=http_body())
    )
    jobs.agent_job("p", str(jobs_root / "h3"), model="arg-model")
    assert json.loads(route.calls.last.request.content)["model"] == "arg-model"


def test_agent_job_http_missing_base(jobs_root, monkeypatch):
    monkeypatch.setenv("ELEARN_WORKER_BACKEND", "http")
    monkeypatch.delenv("ELEARN_WORKER_BASE_URL", raising=False)
    monkeypatch.setenv("ELEARN_WORKER_MODEL", "m")
    with pytest.raises(ValueError, match="ELEARN_WORKER_BASE_URL is not set"):
        jobs.agent_job("p", str(jobs_root / "h4"))


def test_agent_job_http_missing_model(jobs_root, monkeypatch):
    monkeypatch.setenv("ELEARN_WORKER_BACKEND", "http")
    monkeypatch.setenv("ELEARN_WORKER_BASE_URL", "https://api.example.com")
    monkeypatch.delenv("ELEARN_WORKER_MODEL", raising=False)
    with pytest.raises(ValueError, match="ELEARN_WORKER_MODEL is not set"):
        jobs.agent_job("p", str(jobs_root / "h5"))


def test_agent_job_http_500(jobs_root, monkeypatch, respx_mock):
    monkeypatch.setenv("ELEARN_WORKER_BACKEND", "http")
    monkeypatch.setenv("ELEARN_WORKER_BASE_URL", "https://api.example.com")
    monkeypatch.setenv("ELEARN_WORKER_MODEL", "m")
    from elearn_mcp import notify

    monkeypatch.setattr(notify, "secret", lambda name: None)
    respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=httpx.Response(500, text="internal failure")
    )
    out = jobs.agent_job("p", str(jobs_root / "h6"))
    assert out["is_error"] is True
    assert out["result"] == "http 500: internal failure"


def test_agent_job_http_connect_timeout(jobs_root, monkeypatch, respx_mock):
    monkeypatch.setenv("ELEARN_WORKER_BACKEND", "http")
    monkeypatch.setenv("ELEARN_WORKER_BASE_URL", "https://api.example.com")
    monkeypatch.setenv("ELEARN_WORKER_MODEL", "m")
    from elearn_mcp import notify

    monkeypatch.setattr(notify, "secret", lambda name: None)
    respx_mock.post("https://api.example.com/chat/completions").mock(
        side_effect=httpx.ConnectTimeout("timed out")
    )
    out = jobs.agent_job("p", str(jobs_root / "h7"))
    assert out["is_error"] is True
    assert out["result"] == "http error: ConnectTimeout"


def test_agent_job_http_bad_response(jobs_root, monkeypatch, respx_mock):
    monkeypatch.setenv("ELEARN_WORKER_BACKEND", "http")
    monkeypatch.setenv("ELEARN_WORKER_BASE_URL", "https://api.example.com")
    monkeypatch.setenv("ELEARN_WORKER_MODEL", "m")
    from elearn_mcp import notify

    monkeypatch.setattr(notify, "secret", lambda name: None)
    respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=httpx.Response(200, text=json.dumps({"choices": []}))
    )
    out = jobs.agent_job("p", str(jobs_root / "h8"))
    assert out["is_error"] is True
    assert out["result"].startswith("bad response:")


def test_agent_job_http_workdir_check(jobs_root, monkeypatch):
    monkeypatch.setenv("ELEARN_WORKER_BACKEND", "http")
    monkeypatch.setenv("ELEARN_WORKER_BASE_URL", "https://api.example.com")
    monkeypatch.setenv("ELEARN_WORKER_MODEL", "m")
    with pytest.raises(ValueError, match="workdir must be inside"):
        jobs.agent_job("p", str(jobs_root.parent / "elsewhere"))


def test_unknown_backend(jobs_root, monkeypatch):
    monkeypatch.setenv("ELEARN_WORKER_BACKEND", "carrier-pigeon")
    with pytest.raises(ValueError, match="unknown worker backend: carrier-pigeon"):
        jobs.agent_job("p", str(jobs_root / "u1"))


def test_backends_info(monkeypatch):
    monkeypatch.delenv("ELEARN_WORKER_BACKEND", raising=False)
    monkeypatch.delenv("ELEARN_AGENT_CMD", raising=False)
    monkeypatch.delenv("ELEARN_WORKER_BASE_URL", raising=False)
    monkeypatch.delenv("ELEARN_WORKER_MODEL", raising=False)
    monkeypatch.setenv("ELEARN_WORKER_API_KEY", "top-secret")
    monkeypatch.setattr(jobs.shutil, "which", lambda cmd: None)
    from elearn_mcp import notify

    monkeypatch.setattr(notify, "secret", lambda name: "top-secret")
    info = jobs.backends_info()
    assert info == {
        "backend": "command",
        "command": "elearn-agent",
        "command_found": False,
        "http_base_url": None,
        "http_model": None,
        "http_key_set": True,
    }
    assert "top-secret" not in json.dumps(info)


def test_backends_info_env(monkeypatch):
    monkeypatch.setenv("ELEARN_WORKER_BACKEND", "http")
    monkeypatch.setenv("ELEARN_AGENT_CMD", "my-agent")
    monkeypatch.setenv("ELEARN_WORKER_BASE_URL", "https://api.example.com")
    monkeypatch.setenv("ELEARN_WORKER_MODEL", "m")
    monkeypatch.delenv("ELEARN_WORKER_API_KEY", raising=False)
    monkeypatch.setattr(jobs.shutil, "which", lambda cmd: "/usr/bin/my-agent")
    from elearn_mcp import notify

    monkeypatch.setattr(notify, "secret", lambda name: None)
    info = jobs.backends_info()
    assert info["backend"] == "http"
    assert info["command"] == "my-agent"
    assert info["command_found"] is True
    assert info["http_base_url"] == "https://api.example.com"
    assert info["http_model"] == "m"
    assert info["http_key_set"] is False


def test_backends_info_sees_keychain_key(monkeypatch):
    monkeypatch.delenv("ELEARN_WORKER_API_KEY", raising=False)
    from elearn_mcp import notify

    monkeypatch.setattr(notify, "secret", lambda name: "from-keychain")
    info = jobs.backends_info()
    assert info["http_key_set"] is True
    assert "from-keychain" not in json.dumps(info)


def test_agent_job_http_null_content_is_bad_response(jobs_root, monkeypatch, respx_mock):
    monkeypatch.setenv("ELEARN_WORKER_BACKEND", "http")
    monkeypatch.setenv("ELEARN_WORKER_BASE_URL", "https://api.example.com")
    monkeypatch.setenv("ELEARN_WORKER_MODEL", "m")
    from elearn_mcp import notify

    monkeypatch.setattr(notify, "secret", lambda name: None)
    body = json.dumps({"choices": [{"message": {"content": None}}]})
    respx_mock.post("https://api.example.com/chat/completions").mock(
        return_value=httpx.Response(200, text=body)
    )
    out = jobs.agent_job("p", str(jobs_root / "h9"))
    assert out["is_error"] is True
    assert out["result"].startswith("bad response")
    assert not (jobs_root / "h9" / "RESULT.md").exists()
