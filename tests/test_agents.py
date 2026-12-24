import json
import subprocess
from argparse import Namespace

import pytest
from rich.console import Console

from rota.domain.models import Account, ProviderState, Window
from rota.engine import agents, commands, doctor_fix, doctor_look
from rota.engine.agents import Choice, Model, Vendor
from rota.engine.doctor import Finding, Report
from rota.ui.agent_picker import AgentPicker

VENDORS = [
    Vendor("codex", "OpenAI", True, "Weekly 36%"),
    Vendor("claude", "Anthropic", True, ""),
    Vendor("agy", "Google", False, "no login"),
]
LISTS = {
    "codex": [Model("gpt-9-x", "GPT-9 X", ("low", "high")), Model("gpt-9-y", "GPT-9 Y")],
    "claude": [Model(f"claude-{n}", f"Claude {n}", ("low", "max")) for n in range(20)],
}


def _state(provider, **account):
    windows = (Window("weekly", "Weekly", 36.0, None), Window("3p-weekly", "Other", 99.0, None, "3p"))
    row = Account(provider, "1", "a@example.test", "x", True, "ok", 1.0, windows=windows)
    from dataclasses import replace

    return ProviderState(provider, provider, [replace(row, **account)])


def test_vendors_follow_the_logins_on_this_machine():
    states = [_state("codex"), _state("claude", status="relogin_required"), ProviderState("agy", "agy")]
    openai, anthropic, google = agents.vendors(states, lambda name: f"/bin/{name}")
    assert (openai.ready, openai.note) == (True, "Weekly 36%")
    assert (anthropic.ready, anthropic.note) == (False, "no login")
    assert google.ready  # nothing registered here: the CLI may well be signed in
    assert agents.default_agent([openai, anthropic, google]) == "codex"
    assert agents.default_agent(VENDORS) == "claude"
    gone = agents.vendors(states, lambda name: None)
    assert {v.note for v in gone} == {"not installed"} and agents.default_agent(gone) is None


def test_model_lists_are_read_from_each_vendor():
    levels = [{"effort": "high"}, {"effort": "low"}, {"effort": "persistent"}]
    codex = {
        "models": [
            {"slug": "b", "priority": 2, "visibility": "list", "supported_reasoning_levels": levels},
            {"slug": "hidden", "priority": 0, "visibility": "hide"},
            {"slug": "a", "display_name": "A", "priority": 1, "visibility": "list"},
        ]
    }
    assert agents.parse_codex(json.dumps(codex)) == [Model("a", "A"), Model("b", "b", ("low", "high"))]
    effort = {
        "supported": True,
        "max": {"supported": True},
        "low": {"supported": True},
        "high": {"supported": False},
    }
    claude = {
        "data": [
            {"id": "claude-x", "display_name": "Claude X", "capabilities": {"effort": effort}},
            {"id": "y"},
        ]
    }
    assert agents.parse_claude(claude) == [Model("claude-x", "Claude X", ("low", "max")), Model("y", "y")]
    agy = "Fetching available models...\ng-4-high\tG Four (High)\ng-4-low\tG Four (Low)\ng-orchestrator\tOrchestrator (N)\n"
    assert agents.parse_agy(agy) == [
        Model("g-4", "G Four", ("low", "high")),
        Model("g-orchestrator", "Orchestrator (N)"),
    ]


def test_a_list_that_cannot_be_read_leaves_the_default(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    assert agents.models("codex") == []


def test_repair_commands_stay_non_interactive_and_scoped(tmp_path):
    for agent in agents.VENDORS:
        argv = agents.repair_argv(Choice(agent, "m-1", "high"), "fix it", (tmp_path,))
        flat = " ".join(argv)
        assert "m-1" in argv and "high" in flat and "fix it" in flat
        assert not any(x in flat for x in ("bypass", "dangerously", "--yolo"))
        plain = agents.repair_argv(Choice(agent), "fix it")
        assert not {"-m", "--model", "--effort"} & set(plain) and "reasoning" not in " ".join(plain)
    claude = agents.repair_argv(Choice("claude", "m-1"), "fix it")
    assert "acceptEdits" in claude and "Bash(git *)" in claude
    assert claude.index("--model") < claude.index("--allowedTools")  # that flag swallows what follows
    codex = agents.repair_argv(Choice("codex"), "fix it", (tmp_path,))
    assert "workspace-write" in codex and codex[codex.index("--add-dir") + 1] == str(tmp_path)
    agy = agents.repair_argv(Choice("agy"), "fix it")
    allowed = json.loads(agy[agy.index("--settings") + 1])["permissions"]["allow"]
    assert "--sandbox" in agy and allowed == [f"command({c})" for c in agents.SHELL]


def test_questions_can_change_nothing():
    claude = agents.question_argv(Choice("claude", "m-1"), "q")
    assert claude[-2:] == ["--tools", ""] and "m-1" in claude
    codex = agents.question_argv(Choice("codex", "m-1"), "q")
    assert codex[codex.index("--sandbox") + 1] == "read-only"
    agy = agents.question_argv(Choice("agy"), "q")
    assert "--settings" not in agy and "--mode" not in agy


def test_no_answer_is_not_an_empty_answer():
    def says(text):
        return lambda argv, cwd, timeout: subprocess.CompletedProcess(argv, 0, text, "")

    refused = "agy: no output produced — a tool required the [command] permission"
    assert doctor_look.look(Choice("agy"), "", [], [], says(refused)) is None
    assert doctor_look.look("claude", "", [], [], says("I cannot do that.")) is None
    assert doctor_look.look("claude", "", [], [], says("[]")) == []


def test_the_message_reaches_the_agent_and_stays_private(tmp_path):
    message = "please look at the coupons of my second account"
    asked = []

    def runner(argv, cwd=None, timeout=600):
        asked.append(argv)
        out = {"git diff": f"+# {message}", "git rev-list": "1"}.get(" ".join(argv[:2]), "")
        return subprocess.CompletedProcess(argv, 0, out, "")

    doctor_look.look(Choice("claude", message=message), "", [], [], runner)
    assert message in asked[-1][2]
    result = doctor_fix.fix(
        Report(),
        Choice("claude", message=message),
        tmp_path,
        runner,
        lambda: set(),
        lambda m: None,
        brief="x",
    )
    assert message in next(c for c in asked if c[:2] == ["claude", "-p"] and "worktree" in c[2])[2]
    assert not result.ok and "copied from the private note" in result.message


def test_a_bulleted_sentence_of_the_message_is_recognized(tmp_path):
    def runner(argv, cwd=None, timeout=600):
        out = {"git diff": "+# Our lab pays for all the shared accounts", "git rev-list": "1"}
        return subprocess.CompletedProcess(argv, 0, out.get(" ".join(argv[:2]), ""), "")

    choice = Choice("claude", message="- Our lab pays for all the shared accounts.")
    result = doctor_fix.fix(Report(), choice, tmp_path, runner, lambda: set(), lambda m: None, brief="x")
    assert "copied from the private note" in result.message


async def _press(*keys, vendors=VENDORS, text=""):
    app = AgentPicker(vendors, lambda agent: LISTS.get(agent, []), "look")
    async with app.run_test(size=(100, 24)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        for key in keys:
            if key == "TEXT":
                await pilot.press(*text)
            else:
                await pilot.press(key)
            await pilot.pause()
    return app


async def test_tab_goes_ahead_with_the_defaults():
    assert (await _press("tab")).return_value == Choice("claude")
    assert (await _press("left", "down", "down", "right", "tab")).return_value == Choice("codex")


async def test_arrows_choose_vendor_model_and_reasoning():
    app = await _press("left", "down", "down", "right", "right", "right", "enter")
    assert app.return_value == Choice("codex", "gpt-9-x", "high")
    assert (await _press("left", *["down"] * 9, "right", "enter")).return_value == Choice("codex", "gpt-9-y")
    app = await _press(*["down"] * 21, "enter")
    assert app.return_value.model == "claude-19" and "Claude 19" in app.picture().plain


async def test_a_message_is_typed_kept_and_dropped():
    kept = await _press("i", "TEXT", "enter", "enter", text="qi hk")
    assert kept.return_value == Choice("claude", message="qi hk")
    assert (await _press("i", "TEXT", "tab", text="ab")).return_value == Choice("claude", message="ab")
    assert (await _press("i", "TEXT", "escape", "enter", text="ab")).return_value == Choice("claude")


async def test_leaving_and_vendors_without_a_login():
    assert (await _press("escape")).return_value is None
    app = await _press("right", "down", "enter", "tab", "q")
    assert app.return_value is None and "agy: no login" in app.picture().plain


FINDING = Finding("warning", "claude-client-id", "Claude Code", "no client id", "teach it", "agent")


ARGS = dict(
    demo=False, json=False, no_fix=False, yes=False, agent=None, model=None, effort=None, message=None
)


def _terminal(monkeypatch, yes=True):
    monkeypatch.setattr("sys.stdin", type("Stdin", (), {"isatty": lambda self: yes})())


def _doctor(monkeypatch, choose, tty=True, **flags):
    monkeypatch.setattr("rota.engine.doctor.run", lambda monitor, demo: Report([FINDING]))
    monkeypatch.setattr("rota.engine.agents.vendors", lambda states: VENDORS)
    monkeypatch.setattr("rota.engine.doctor_fix._identities", lambda: {"real@example.org"})
    _terminal(monkeypatch, tty)
    monkeypatch.setattr(commands, "_inbox", lambda history: None)
    used = []

    def fix(report, agent, **kw):
        used.append(agent)
        return doctor_fix.FixResult(True, "done")

    monkeypatch.setattr(doctor_fix, "fix", fix)
    commands.doctor(
        Namespace(history=None), Namespace(**{**ARGS, **flags}), Console(quiet=True), choose=choose
    )
    return used


def test_doctor_uses_what_was_picked_and_starts_nothing_without_a_pick(monkeypatch):
    picked = Choice("codex", "gpt-9-x", "high", "hm")
    assert _doctor(monkeypatch, lambda *a: picked) == [picked]
    assert _doctor(monkeypatch, lambda *a: None) == []


def test_flags_and_yes_skip_the_picker(monkeypatch):
    def never(*a):
        pytest.fail("the picker must not open")

    assert _doctor(monkeypatch, never, yes=True) == [Choice("claude")]
    assert _doctor(monkeypatch, never, agent="codex", model="gpt-9-x", effort="low") == [
        Choice("codex", "gpt-9-x", "low")
    ]
    assert _doctor(monkeypatch, never, agent="agy") == []  # not signed in


def test_without_a_terminal_only_a_go_ahead_starts_an_agent(monkeypatch, tmp_path):
    never = lambda *a: pytest.fail("the picker must not open")  # noqa: E731
    assert _doctor(monkeypatch, never, tty=False) == []
    assert _doctor(monkeypatch, never, tty=False, agent="codex") == [Choice("codex")]
    assert _doctor(monkeypatch, never, tty=False, yes=True) == [Choice("claude")]
    monkeypatch.setattr(commands, "_inbox", lambda history: object())
    monkeypatch.setattr(commands, "_work", lambda *a: pytest.fail("must not take a note"))
    monitor = Namespace(history=None, refresh=lambda: [])
    args = Namespace(**ARGS, notes_command="work", number=None)
    assert commands.notes(monitor, args, Console(quiet=True), choose=never) == 1


def test_a_pasted_secret_is_masked_before_it_reaches_a_command_line(monkeypatch):
    pasted = "real@example.org gets 401 with ya29.abcdefghijk"
    for used in (
        _doctor(monkeypatch, lambda *a: Choice("claude", message=pasted)),
        _doctor(monkeypatch, None, agent="claude", message=pasted),
    ):
        assert used[0].message == "<account> gets 401 with <secret>"


@pytest.mark.parametrize(
    ("message", "public", "found"),
    [
        ("my lab pays", "# My lab  pays for it", True),
        ("```\nmy lab pays\n```", "# my lab pays", True),
        ("first line here\nsecond", "x = 1  # first line here", True),
        ("coupons", "coupons = 3", False),
        ("lab-west", "# for lab-west", True),
        ("It is odd. We pay by grant. Look at it", "# we pay by grant", True),
        ("", "anything", False),
    ],
)
def test_short_and_fenced_messages_are_recognized_when_published(message, public, found):
    assert doctor_fix._repeats(public, message) is found


def test_the_configured_agy_is_used_everywhere(monkeypatch):
    monkeypatch.setenv("ROTA_AGY", "/opt/agy-4242")
    monkeypatch.setattr("shutil.which", lambda name: None)
    google = agents.vendors([])[2]
    assert google.ready
    assert (
        agents.repair_argv(Choice("agy"), "x")[0]
        == agents.question_argv(Choice("agy"), "x")[0]
        == "/opt/agy-4242"
    )


def test_model_flags_need_an_agent(capsys):
    from rota.cli import main

    with pytest.raises(SystemExit):
        main(["doctor", "--model", "m-1"])
    assert "need --agent" in capsys.readouterr().err
