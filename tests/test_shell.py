import pytest

from rota.system.shell import MANY, launches

CODEX = {
    "codex exec -s read-only 'review this'": 1,
    "cd /work/web && codex -m gpt-6.3-astra exec - < brief.md": 1,
    f"codex -C /{'long/' * 80}web exec 'go'": 1,
    "FOO=1 BAR='a b' timeout -k 5 600 nohup ~/bin/codex exec x > log 2>&1 &": 1,
    "env -u CLAUDECODE codex exec x": 1,
    'bash -lc "cd web; codex exec \\"go\\""': 1,
    'OUT="$(codex exec x | tail -1)"; echo "$OUT"': 1,
    "echo `codex exec x`": 1,
    "(codex exec a & codex exec b & wait)": 2,
    'tmux new-session -d -s w "codex exec x"': 1,
    "tmux new-window codex exec x": 1,
    "for d in a b c; do codex exec $d; done": MANY,
    "if true; then for d in a b; do codex exec $d; done; fi": MANY,
    "ls | xargs -n 1 codex exec": MANY,
    "codex exec x; while kill -0 $pid; do sleep 2; done": 1,
    "for i in 1 2; do echo $i; done; codex exec x": 1,
    "cat <<< hello\ncodex exec x": 1,
    "codex -m exec exec x": 1,
    "cat <<'EOF' > p.md\nsay codex exec\nEOF\ncodex exec - < p.md": 1,
    'codex exec "a prompt that was cut off': 1,
    "grep -rn 'codex exec' docs": 0,
    'rg "codex exec" && echo codex exec': 0,
    "cat > notes.md <<EOF\ncodex exec x\nEOF": 0,
    "ls  # codex exec x": 0,
    "ps aux | grep codex | grep exec": 0,
    "git commit -m 'run codex exec; codex exec twice'": 0,
    "codex exec --help": 0,
    "codex --profile parallel exec x": 1,
    "codex help exec": 0,
    "tmux send-keys -t editor -l 'codex exec demo'": 0,
    "codex -m exec": 0,
    "tmux set-buffer 'codex exec demo'": 0,
    "codex --version": 0,
    "codex": 0,
    "claude -p 'use codex exec'": 0,
    "$TOOL exec x": 0,
    "": 0,
}


@pytest.mark.parametrize("command", CODEX)
def test_codex_counts_where_the_shell_would_run_it(command):
    assert launches(command, "codex") == CODEX[command]


def test_claude_counts_only_without_a_person():
    assert launches("git diff | claude --model opus -p 'review' --output-format json", "claude") == 1
    assert launches("claude --print hi; claude -p hi", "claude") == 2
    assert launches("claude --resume s4242", "claude") == launches("claude mcp list", "claude") == 0
