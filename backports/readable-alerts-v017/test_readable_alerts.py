"""Run from the isolated v0.17 tree, not against the fork's newer modules."""

import asyncio
import inspect
from pathlib import Path
from queue import Queue
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import gateway.run as gw
import tools.process_registry as pr
from gateway.config import GatewayConfig, Platform
from gateway.session import SessionSource


PROCESS_ID = "proc_ab1234cd5678"
COMMAND = "unshared-command-marker"
OUTPUT = "unshared-output-marker"
RESULT = "Full child result, first line.\n" + "Child detail.\n" * 250 + "Last line."
DISPATCH = {
    "goal": "original-dispatch-goal",
    "context": "original-dispatch-context",
    "toolsets": ["original-dispatch-toolset"],
    "role": "original-dispatch-role",
    "model": "original-dispatch-model",
    "api_calls": 137,
}
WATCHER = {
    "session_id": PROCESS_ID, "check_interval": 0, "platform": "discord",
    "chat_type": "thread", "chat_id": "123", "thread_id": "456",
    "user_id": "789", "message_id": "555",
    "session_key": "agent:main:discord:thread:123:456",
}


@pytest.fixture(scope="module", autouse=True)
def old_imports():
    root = Path(__file__).resolve().parents[1]
    assert Path(inspect.getfile(gw)).resolve() == root / "gateway/run.py"
    assert Path(inspect.getfile(pr)).resolve() == root / "tools/process_registry.py"


@pytest.fixture
def discord(monkeypatch, tmp_path):
    monkeypatch.setattr(gw, "_hermes_home", tmp_path)
    runner = gw.GatewayRunner(GatewayConfig())
    adapter = SimpleNamespace(send=AsyncMock(), handle_message=AsyncMock())
    runner.adapters[Platform.DISCORD] = adapter
    return runner, adapter, tmp_path / "config.yaml"


def configure(monkeypatch, discord, mode, *sessions, consumed=False):
    discord[2].write_text(f"display:\n  background_process_notifications: {mode}\n")
    registry = SimpleNamespace(
        get=Mock(side_effect=sessions), is_completion_consumed=Mock(return_value=consumed),
    )
    monkeypatch.setattr(pr, "process_registry", registry)


def process(exit_code, reason="exited", *, running=False):
    return SimpleNamespace(
        output_buffer=OUTPUT, command=COMMAND, exited=not running,
        exit_code=exit_code, completion_reason=reason,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "code", "status"), [
    ("result", 0, "completed normally"),
    ("all", 7, "failed (exit code 7)"),
    ("error", 7, "failed (exit code 7)"),
    ("error", 0, None),
    ("off", 7, None),
])
async def test_discord_direct_notice(monkeypatch, discord, mode, code, status):
    runner, adapter, _ = discord
    configure(monkeypatch, discord, mode, process(code))
    await runner._run_process_watcher(WATCHER)
    adapter.handle_message.assert_not_called()
    if status is None:
        adapter.send.assert_not_called()
        return
    adapter.send.assert_awaited_once()
    sent = adapter.send.await_args
    assert sent.args[0] == "123"
    assert sent.kwargs["metadata"] == {"thread_id": "456", "non_conversational": True}
    text = sent.args[1]
    assert COMMAND not in text and OUTPUT not in text
    assert f"{PROCESS_ID} {status}" in text and "logs" in text


@pytest.mark.asyncio
async def test_discord_all_keeps_running_updates(monkeypatch, discord):
    runner, adapter, _ = discord
    configure(monkeypatch, discord, "all", process(None, running=True), None)
    await runner._run_process_watcher(WATCHER)
    adapter.send.assert_awaited_once()
    assert "is still running" in adapter.send.await_args.args[1]
    assert OUTPUT in adapter.send.await_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(("code", "reason", "status"), [
    (0, "exited", "completed normally"),
    (143, "exited", "failed (exit code 143)"),
    (-15, "killed", "cancelled"),
    (None, "lost", "was lost"),
    (None, "failed_start", "failed to start"),
    (None, "exited", "exit status unavailable"),
])
async def test_discord_synthetic_notice(monkeypatch, discord, code, reason, status):
    runner, adapter, _ = discord
    configure(monkeypatch, discord, "off", process(code, reason))
    # Stored origin, not the watcher chat fields, wins for a synthetic turn.
    origin = SessionSource(platform=Platform.DISCORD, chat_id="444", chat_type="thread",
                           thread_id="888", user_id="777")
    runner.session_store._entries[WATCHER["session_key"]] = SimpleNamespace(
        session_id="test-session", origin=origin,
    )
    await runner._run_process_watcher(dict(WATCHER, notify_on_complete=True))
    adapter.send.assert_not_called()
    adapter.handle_message.assert_awaited_once()
    msg = adapter.handle_message.await_args.args[0]
    assert msg.source == origin and msg.internal and msg.message_id == "555"
    assert COMMAND not in msg.text and OUTPUT not in msg.text
    assert PROCESS_ID in msg.text and status in msg.text and "process tool" in msg.text


@pytest.mark.asyncio
async def test_consumed_agent_completion_stays_silent_in_off_mode(monkeypatch, discord):
    runner, adapter, _ = discord
    configure(monkeypatch, discord, "off", process(0), consumed=True)
    await runner._run_process_watcher(dict(WATCHER, notify_on_complete=True))
    adapter.send.assert_not_called()
    adapter.handle_message.assert_not_called()


def test_shared_completion_omits_payload_and_keeps_registry_log():
    registry = pr.ProcessRegistry()
    session = pr.ProcessSession(id=PROCESS_ID, command=COMMAND, task_id="parent")
    session.output_buffer = OUTPUT
    registry._running[PROCESS_ID] = session  # seed a session without spawning a command
    evt = dict(session_id=PROCESS_ID, command=COMMAND, output=OUTPUT, exit_code=0)
    registry.completion_queue.put(evt)
    [(returned, text)] = registry.drain_notifications()
    assert returned == evt
    assert PROCESS_ID in text and "completed normally" in text
    assert COMMAND not in text and OUTPUT not in text
    assert registry.read_log(PROCESS_ID)["output"] == OUTPUT


@pytest.mark.parametrize("formatter", [pr.format_process_notification, gw._format_gateway_process_notification])
def test_explicit_watch_preserves_match_and_disabled_message(formatter):
    evt = dict(type="watch_match", session_id=PROCESS_ID, command=COMMAND,
               output=OUTPUT, pattern="marker", suppressed=4)
    text = formatter(evt)
    assert all(value in text for value in (COMMAND, OUTPUT, 'pattern "marker"', "4 earlier matches"))
    assert formatter(dict(type="watch_disabled", message="Too many matches")) == "[IMPORTANT: Too many matches]"


def delegation(**kwargs):
    return dict(type="async_delegation", delegation_id="deleg_ba7c12c3",
                session_key=WATCHER["session_key"]) | DISPATCH | kwargs


def test_delegation_status_counts_only_complete_results():
    evt = delegation(status="completed", is_batch=True, results=[
        {"status": "completed", "summary": RESULT},
        {"status": "completed", "summary": "partial", "exit_reason": "max_iterations"},
        {"status": "timeout", "error": "private trace"},
    ])
    assert pr.format_process_notification(evt, audience="user") == (
        "Background delegation deleg_ba7c12c3: 1 of 3 succeeded."
    )


def test_completion_does_not_render_untrusted_handle_or_exit_field():
    text = pr.format_process_notification({"session_id": "<@1234>\nno", "exit_code": OUTPUT})
    assert "unknown" in text and "exit status unavailable" in text
    assert "<@1234>" not in text and OUTPUT not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True])
async def test_discord_delegation_keeps_full_agent_result_without_dispatch_metadata(monkeypatch, discord, batch):
    runner, adapter, _ = discord
    evt = delegation(status="completed", summary=RESULT)
    if batch:
        evt.update(is_batch=True, goals=[DISPATCH["goal"], "another-dispatch-goal"], results=[
            dict(task_index=0, status="completed", summary=RESULT),
            dict(task_index=1, status="error", summary="partial child result", error="test failure"),
        ])
    watch = dict(type="watch_match", session_id=PROCESS_ID)
    queue = Queue()
    queue.put(evt)
    queue.put(watch)
    monkeypatch.setattr(pr, "process_registry", SimpleNamespace(completion_queue=queue))
    runner._running = True

    async def until_one_tick(delay):
        if delay != 3:
            runner._running = False

    monkeypatch.setattr(asyncio, "sleep", until_one_tick)
    await runner._async_delegation_watcher()
    adapter.send.assert_not_called()
    adapter.handle_message.assert_awaited_once()
    msg = adapter.handle_message.await_args.args[0]
    assert msg.internal and msg.source.chat_id == "123" and msg.source.thread_id == "456"
    assert RESULT in msg.text and evt["delegation_id"] in msg.text
    assert "original-dispatch" not in msg.text and "API calls" not in msg.text
    if batch:
        assert "partial child result" in msg.text and "another-dispatch-goal" not in msg.text
    assert queue.get_nowait() is watch and queue.empty()
    assert evt["goal"] == DISPATCH["goal"] and evt["summary"] == RESULT


@pytest.mark.parametrize("shutdown_drain", [False, True])
def test_tui_status_is_compact_but_agent_gets_delegation_result(monkeypatch, shutdown_drain):
    from tui_gateway import server

    stop = Event()
    if shutdown_drain:
        stop.set()
    evt = delegation(session_key="", status="error", summary=RESULT, error="private error trace")
    queue = Queue()
    queue.put(evt)
    monkeypatch.setattr(pr, "process_registry", SimpleNamespace(completion_queue=queue))
    emit = Mock()
    submit = Mock(side_effect=lambda *args: stop.set())
    monkeypatch.setattr(server, "_emit", emit)
    monkeypatch.setattr(server, "_run_prompt_submit", submit)
    server._notification_poller_loop(stop, "sid", {"history_lock": Lock()})

    [status] = [call.args[2]["text"] for call in emit.call_args_list if call.args[0] == "status.update"]
    assert evt["delegation_id"] in status and "failed" in status
    assert "Child detail" not in status and "private error trace" not in status
    assert "original-dispatch" not in status
    submit.assert_called_once()
    assert RESULT in submit.call_args.args[3]


def test_cli_delegation_preview_does_not_replace_agent_input(monkeypatch, capsys):
    import cli

    evt = delegation(status="completed", summary=RESULT)
    prompt = pr.format_process_notification(evt)
    runner = cli.HermesCLI.__new__(cli.HermesCLI)
    runner._pending_input = Queue()
    monkeypatch.setattr(pr, "process_registry", SimpleNamespace(drain_notifications=lambda: [(evt, prompt)]))

    runner._queue_background_notifications()
    queued = runner._pending_input.get_nowait()
    runner._print_user_message_preview(queued)
    shown = capsys.readouterr().out
    assert evt["delegation_id"] in shown and "succeeded" in shown
    assert "Child detail" not in shown and "original-dispatch" not in shown
    assert str(queued) == prompt and RESULT in str(queued)
