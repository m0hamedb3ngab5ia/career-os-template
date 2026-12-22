"""One headless skill call: build the `claude -p` command, stream its output, classify the outcome.

`claude -p "/score-job data/jobs/<id>"` expands the skill. With `--output-format stream-json --verbose` the CLI
prints one JSON event per line: `system/init` (session id, MCP server status), `assistant` / `user` turns, an
optional `rate_limit_event`, and one final `result` event whose `result` is the skill's text. The skill's last
line is `RESULT: {json}`; `validate_result` checks it names this job and has the stage's required fields.

Classification prefers structured signals: the assistant message `error` field (`authentication_failed`,
`rate_limit`, `billing_error`), a `rate_limit_event` with status `rejected`, `permission_denials` on the result,
MCP servers reported `needs-auth`. Only when the call failed with none of those does it match the error text
against `runs.usage_limit_patterns` / `runs.auth_patterns`. A reset time in the text is never parsed or trusted.

Outcomes: ok | usage_limit | auth_required | permission_denied | timeout | cancelled | skill_error |
invalid_result | error.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from careeros.runs.config import KIND_FLAGS, KIND_ONLY_TOOLS, RunsConfig, allowed_tools_for

OUTCOMES = ("ok", "usage_limit", "auth_required", "permission_denied", "timeout", "cancelled", "skill_error",
            "invalid_result", "error", "time_budget", "stalled")  # time_budget: the runner cut the job at the run's budget
# Stall guard (user 2026-12-14, JobScore AGREE page): a browser session that repeats one action or goes silent is
# killed and handed off, never left to hang until the job timeout. Calibration knobs, not config yet.
STALL_REPEATS = 5     # the same browser tool call this many times in a row
STALL_IDLE_S = 180.0  # no stream event this long once the session has used the browser
# An outcome that ends the whole run at once (the next job would hit the same wall).
HARD_STOPS = ("usage_limit", "auth_required", "permission_denied", "cancelled")
RESULT_RE = re.compile(r"^[\s`*>\-]*RESULT:[*\s]*(\{.*\})[\s`*]*$")  # tolerates `RESULT: ..`, - **RESULT:** ..
SCORE_DECISIONS = ("prepare", "skip")
PREPARE_STATUSES = ("queued", "needs_review", "skipped")
# apply-job sets applied | needs_review itself; a refused/failed attempt leaves the job where it was.
APPLY_STATUSES = ("applied", "needs_review", "queued", "prepared", "skipped")
# `staged`: assisted mode (CAREEROS_AUTO_SUBMIT=0): the form is filled, nothing clicked, status needs_review.
APPLY_OUTCOMES = ("submitted", "staged", "needs_review", "blocked", "failed")
_AUTH_ERRORS = ("authentication_failed",)
_LIMIT_ERRORS = ("rate_limit", "billing_error")


@dataclass
class HeadlessResult:
    exit_code: int | None = None
    timed_out: bool = False
    cancelled: bool = False
    session_id: str | None = None
    saw_result: bool = False
    saw_init: bool = False
    result_text: str = ""
    is_error: bool = False
    subtype: str | None = None
    num_turns: int | None = None
    cost_usd: float | None = None
    permission_denials: list[dict[str, Any]] = field(default_factory=list)
    api_errors: list[str] = field(default_factory=list)
    rate_limit_rejected: bool = False
    mcp_status: dict[str, str] = field(default_factory=dict)
    stderr_tail: str = ""
    bad_lines: int = 0
    events: int = 0
    duration_s: float = 0.0
    stalled: str = ""      # why the stall guard killed the session ("" = it did not)
    last_url: str = ""     # the last URL the session navigated to (for the hand-off)
    browser_used: bool = False
    last_event_t: float = 0.0
    _sig: str = field(default="", repr=False)
    _repeats: int = field(default=0, repr=False)

    def summary(self) -> dict[str, Any]:
        return {"exit_code": self.exit_code, "timed_out": self.timed_out, "cancelled": self.cancelled,
                "session_id": self.session_id, "subtype": self.subtype, "is_error": self.is_error,
                "num_turns": self.num_turns, "cost_usd": self.cost_usd,
                "permission_denials": [d.get("tool_name") for d in self.permission_denials],
                "api_errors": self.api_errors, "events": self.events, "duration_s": round(self.duration_s, 1),
                **({"stalled": self.stalled, "last_url": self.last_url} if self.stalled else {})}


def untrusted(text: Any, source: str) -> str:
    """REQ-108: outside text (posting, JD, email, imported page) as one delimited data block for a prompt; any
    `<untrusted` / `</untrusted` inside the text is defused so it cannot close the block early."""
    body = re.sub(r"<(/?untrusted)", r"&lt;\1", str(text or ""), flags=re.I)
    return f'<untrusted source="{source}">\n{body}\n</untrusted>'


SHELL_RULE = ("Headless run, --permission-mode dontAsk: a tool call outside the allowlist is refused. "
              "Shell: one command per Bash call, no `;`, `&&`, `|`, `2>&1 |`, `python -c` or `echo $?`; read files "
              "with the file tools listed below (Read, Grep when listed), not sed/cat/grep; read the exit code from "
              "the tool result. Allowed tools: ")


def skill_prompt(prompt: str) -> str:
    """`/name args` -> plain instructions, for CLIs that cannot expand Claude Code slash commands (REQ-158)."""
    m = re.match(r"/([\w-]+)\s*(.*)", prompt, re.S)
    return f"Read .claude/skills/{m.group(1)}/SKILL.md and follow it for: {m.group(2)}" if m else prompt


LEAN_SYSTEM_PROMPT = ("You are a headless career-os worker. Follow the skill text below exactly; use only the "
                      "allowed tools; end with the RESULT line the skill asks for.")


def build_command(cfg: RunsConfig, prompt: str, session_id: str | None = None, kind: str | None = None,
                  extra_tools: list[str] | tuple = (), lean: str | None = None) -> list[str]:
    """`lean` (claude only) = the shared text (skill, config, profile), sent as the system prompt: the CLI caches that
    block on its own, so the next job reads it instead of writing it again. The prompt then
    carries only the job, and slash commands, MCP servers, unlisted tool definitions and the default system prompt
    are left out (about 1/3 of the per-call context)."""
    model = cfg.models.get(kind or "") or cfg.model
    if cfg.cli != "claude":  # no --allowedTools, session id or settings sources: their sandbox is the limit
        cmd = list(cfg.headless_cmd) + (["-m", model] if model else [])
        return cmd + (["-p"] if cfg.cli == "gemini" else []) + [skill_prompt(prompt)]
    cmd, it = [], iter(cfg.headless_cmd)
    # the per-kind list is the only allowlist: drop any configured one (and its value). KIND_ONLY kinds also load
    # project settings only: local allow-rules would widen their list (project is kept: it carries the skills)
    drop = ("--allowedTools", "--allowed-tools") + (("--setting-sources",) if kind in KIND_ONLY_TOOLS else ())
    for a in it:
        if a in drop:
            next(it, None)
        elif not a.startswith(tuple(f"{d}=" for d in drop)):
            cmd.append(a)
    tools = allowed_tools_for(cfg, kind, extra_tools)
    if tools:
        cmd += ["--allowedTools", ",".join(tools)]
        # skills say it too, but models still chain under dontAsk; a configured prompt is kept, the rule appended
        rule = SHELL_RULE + ", ".join(tools)
        i = cmd.index("--append-system-prompt") + 1 if "--append-system-prompt" in cmd else len(cmd)
        if i < len(cmd):
            cmd[i] = f"{cmd[i]}\n\n{rule}"
        else:
            cmd += ["--append-system-prompt", rule]
    cmd += [f for f in KIND_FLAGS.get(kind or "", []) if f not in cmd]
    if not any(a.startswith("--setting-sources") for a in cmd):  # user-scope hooks (Stop) would eat the RESULT line
        cmd += ["--setting-sources", "project" if kind in KIND_ONLY_TOOLS else "project,local"]
    if model and "--model" not in cmd:
        cmd += ["--model", model]
    if session_id and "--session-id" not in cmd:
        cmd += ["--session-id", session_id]
    if lean:
        names = list(dict.fromkeys(t.split("(")[0] for t in tools))
        cmd += ["--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--disable-slash-commands",
                "--system-prompt", f"{LEAN_SYSTEM_PROMPT}\n\n{lean}"] + (["--tools", ",".join(names)] if names else [])
        return cmd + ["--", prompt]  # --mcp-config takes several values: without `--` it eats the prompt
    return cmd + [prompt]


def feed(r: HeadlessResult, line: str) -> None:
    """Fold one stream-json line into `r`."""
    line = line.strip()
    if not line:
        return
    try:
        ev = json.loads(line)
    except json.JSONDecodeError:
        r.bad_lines += 1
        return
    if not isinstance(ev, dict):
        r.bad_lines += 1
        return
    r.events += 1
    r.session_id = ev.get("session_id") or r.session_id
    kind = ev.get("type")
    if kind == "system" and ev.get("subtype") == "init":
        r.saw_init = True
        for s in ev.get("mcp_servers") or []:
            if isinstance(s, dict) and s.get("name"):
                r.mcp_status[str(s["name"])] = str(s.get("status") or "")
    elif kind == "assistant":
        if ev.get("error"):
            r.api_errors.append(str(ev["error"]))
        _track_browser(r, ev)
    elif kind == "rate_limit_event":
        info = ev.get("rate_limit_info") or {}
        if str(info.get("status") or "").lower() == "rejected":
            r.rate_limit_rejected = True
    elif kind == "result":
        r.saw_result = True
        if "result" in ev or "status" not in ev:  # gemini's result carries a status, its text came in messages
            r.result_text = str(ev.get("result") or "")
        r.is_error = bool(ev.get("is_error")) or ev.get("status") not in (None, "success")
        r.subtype = ev.get("subtype")
        r.num_turns = ev.get("num_turns")
        r.cost_usd = ev.get("total_cost_usd")
        r.permission_denials = [d for d in ev.get("permission_denials") or [] if isinstance(d, dict)]

    # Codex CLI (exec --json) and Gemini CLI (--output-format stream-json) events, REQ-158
    elif kind in ("thread.started", "init"):
        r.saw_init = True
        r.session_id = ev.get("thread_id") or r.session_id
    elif kind == "item.completed" and (ev.get("item") or {}).get("type") == "agent_message":
        r.result_text = str(ev["item"].get("text") or "")
    elif kind == "turn.completed":
        r.saw_result = True
    elif kind == "turn.failed":
        r.saw_result = r.is_error = True
        err = ev.get("error")
        r.result_text = str(err.get("message") if isinstance(err, dict) else err or "")
    elif kind == "message" and ev.get("role") == "assistant":
        r.result_text = (r.result_text if ev.get("delta") else "") + str(ev.get("content") or "")


def _track_browser(r: HeadlessResult, ev: dict[str, Any]) -> None:
    """Stall guard input: the last URL and how often the same browser call repeated in a row."""
    content = (ev.get("message") or {}).get("content") if isinstance(ev.get("message"), dict) else None
    for c in content if isinstance(content, list) else []:
        if not (isinstance(c, dict) and c.get("type") == "tool_use" and "chrome" in str(c.get("name"))):
            continue
        r.browser_used = True
        inp = c.get("input") if isinstance(c.get("input"), dict) else {}
        if isinstance(inp.get("url"), str):
            r.last_url = inp["url"]
        sig = f"{c.get('name')}:{json.dumps(inp, sort_keys=True)}"
        r._repeats = r._repeats + 1 if sig == r._sig else 1
        r._sig = sig
        if r._repeats >= STALL_REPEATS and not r.stalled:
            r.stalled = f"same browser action {r._repeats} times in a row ({str(c.get('name')).rsplit('__', 1)[-1]})"


def parse_stream(lines: Iterable[str]) -> HeadlessResult:
    r = HeadlessResult(exit_code=0)
    for line in lines:
        feed(r, line)
    return r


def parse_result_line(text: str) -> dict[str, Any] | None:
    """The last `RESULT: {json}` line in the skill's text, parsed; None when absent or not JSON."""
    for line in reversed((text or "").splitlines()):
        m = RESULT_RE.match(line)
        if m:
            try:
                got = json.loads(m.group(1))
            except json.JSONDecodeError:
                return None
            return got if isinstance(got, dict) else None
    return None


def validate_result(stage: str, job_id: str, res: dict[str, Any]) -> list[str]:
    """Problems with a skill RESULT for this stage (empty = valid). A RESULT with `error` is valid here:
    `classify` reports it as `skill_error`."""
    probs = []
    if stage in ("inbox_sync", "extract_master", "review", "resume_edit", "learn_voice"):  # not about one job; any RESULT object is its summary
        return probs
    if str(res.get("job_id") or "") != job_id:
        probs.append(f"RESULT job_id {res.get('job_id')!r} is not {job_id!r}")
    if "error" in res:
        return probs
    if stage == "score" and res.get("decision") not in SCORE_DECISIONS:
        probs.append(f"RESULT decision {res.get('decision')!r} not in {SCORE_DECISIONS}")
    if stage == "prepare" and res.get("status") not in PREPARE_STATUSES:
        probs.append(f"RESULT status {res.get('status')!r} not in {PREPARE_STATUSES}")
    if stage == "apply":
        if not res.get("outcome"):
            probs.append("RESULT has no outcome")
        elif res.get("outcome") not in APPLY_OUTCOMES:
            probs.append(f"RESULT outcome {res.get('outcome')!r} not in {APPLY_OUTCOMES}")
        if res.get("status") not in APPLY_STATUSES:
            probs.append(f"RESULT status {res.get('status')!r} not in {APPLY_STATUSES}")
    return probs


def _matches(patterns: list[str], text: str) -> bool:
    return any(re.search(p, text, re.I) for p in patterns)


def chrome_connected(r: HeadlessResult) -> bool:
    """True when the init event listed the claude-in-chrome MCP server as connected."""
    return any("chrome" in name.lower() and st == "connected" for name, st in r.mcp_status.items())


def classify(r: HeadlessResult, cfg: RunsConfig, stage: str, job_id: str) -> tuple[str, str]:
    """(outcome, detail). `detail` is for humans; it never carries a reset time parsed from text."""
    if r.cancelled:
        return "cancelled", "run cancelled"
    if r.stalled:
        return "stalled", f"{r.stalled}; last url {r.last_url or 'unknown'}"
    if r.timed_out:
        return "timeout", f"no final result within {cfg.job_timeout_minutes.get(stage)} min; process killed"
    if any(e in _AUTH_ERRORS for e in r.api_errors):
        return "auth_required", "Claude Code is not logged in (authentication_failed): run `claude` and /login"
    if r.rate_limit_rejected or any(e in _LIMIT_ERRORS for e in r.api_errors):
        return "usage_limit", "subscription usage limit reached; the run stops and retries at the next slot"
    need_auth = [n for n in cfg.required_mcp_servers
                 if any(n.lower() in name.lower() and st in ("needs-auth", "needs_auth", "failed")
                        for name, st in r.mcp_status.items())]
    if need_auth:
        return "auth_required", f"MCP server(s) {', '.join(need_auth)} need auth: run `claude` and /mcp once"
    if stage in ("apply", "inbox_sync") and r.saw_init and not chrome_connected(r):
        return "auth_required", ("Chrome not connected (claude-in-chrome MCP missing at startup): open Chrome, "
                                 "check the Claude extension is on and signed in, then rerun")
    res = parse_result_line(r.result_text) if r.saw_result else None
    failed = r.is_error or (r.exit_code not in (0, None)) or not r.saw_result
    if failed and res is None:
        text = f"{r.result_text}\n{r.stderr_tail}"
        if _matches(cfg.usage_limit_patterns, text):
            return "usage_limit", "subscription usage limit reached (from the error text)"
        if _matches(cfg.auth_patterns, text):
            return "auth_required", "Claude Code needs a login (from the error text): run `claude` and /login"
        if r.permission_denials:
            return "permission_denied", _denied(r)
        tail = (r.stderr_tail or r.result_text).strip().splitlines()[-1:] or [""]
        return "error", f"exit {r.exit_code}{'' if r.saw_result else ', no result event'}: {tail[0][:200]}"
    if res is None:
        if r.permission_denials:
            return "permission_denied", _denied(r)
        return "invalid_result", "no RESULT line in the skill output"
    if (stage == "extract_master" and r.permission_denials and "error" not in res
            and res.get("outcome") not in ("proposed", "unchanged")):
        # denials are session-cumulative: a denied call the skill recovered from still ends proposed/unchanged
        return "permission_denied", _denied(r)  # otherwise a refused tool call is not a completed import
    probs = validate_result(stage, job_id, res)
    if probs:
        if r.permission_denials:  # the denial made the skill stop early: a setup error, not the job's fault
            return "permission_denied", _denied(r)
        return "invalid_result", "; ".join(probs)
    if "error" in res:
        if "mcp_unavailable" in str(res["error"]).lower():
            return "auth_required", f"the skill could not use its MCP server ({res['error']}): run `claude`, /mcp"
        if str(res["error"]) in ("chrome_not_connected", "gmail_signed_out"):  # inbox-sync reads Gmail in Chrome
            return "auth_required", (f"{res['error']}: open Chrome with the Claude extension on, sign in to Gmail "
                                     "there, then rerun")
        return "skill_error", str(res["error"])[:200]
    if stage == "apply" and res.get("outcome") == "failed":
        reason = str(res.get("reason") or "")
        if re.search(r"chrome|mcp", reason, re.I):
            return "auth_required", (f"Chrome not connected ({reason[:120]}): open Chrome, check the Claude "
                                     "extension is on and signed in, then rerun")
        return "skill_error", reason[:200] or "apply-job failed"
    return "ok", ""


def _denied(r: HeadlessResult) -> str:
    tools = sorted({str(d.get("tool_name")) for d in r.permission_denials})
    cmds = [str((d.get("tool_input") or {}).get("command"))[:160] for d in r.permission_denials
            if isinstance(d.get("tool_input"), dict) and d["tool_input"].get("command")]
    seen = f" (command: {cmds[0]})" if cmds else ""
    return (f"tool(s) denied: {', '.join(tools)}{seen}; add them to pipeline.yaml llm.allowed_tools if the skill "
            "needs them, or run one command per Bash call")


# --------------------------------------------------------------------------------------------------------
# process runner (the default; tests inject their own `invoke`)
# --------------------------------------------------------------------------------------------------------

Invoke = Callable[[list[str], str, dict[str, str], float, Path], HeadlessResult]


def invoke(cmd: list[str], cwd: str, env: dict[str, str], timeout_s: float, stream_path: Path,
           cancel: threading.Event | None = None, idle_s: float = STALL_IDLE_S) -> HeadlessResult:
    """Run `cmd`, tee stdout (stream-json) to `stream_path`, fold events into a HeadlessResult. Kills the whole
    process group on timeout, cancel or a stall (`r.stalled`: a repeated browser call, or `idle_s` without any
    event once the browser was used)."""
    from careeros.credentials import redactor_for_root

    r = HeadlessResult()
    start = r.last_event_t = time.monotonic()
    stream_path.parent.mkdir(parents=True, exist_ok=True)
    # stored login passwords (file + keychain) never reach the run log or the result; read once here, so a
    # `creds set` during this run is not masked until the next run
    redact = redactor_for_root(Path(cwd))
    try:
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                start_new_session=True, bufsize=1)
    except (FileNotFoundError, PermissionError) as e:
        r.exit_code, r.stderr_tail = 127, f"{cmd[0]}: {e}"
        return r
    err_chunks: list[str] = []

    def pump_out() -> None:
        with stream_path.open("a", encoding="utf-8") as f:
            for line in proc.stdout:  # type: ignore[union-attr]
                line = redact(line)
                f.write(line)
                f.flush()
                r.last_event_t = time.monotonic()
                feed(r, line)

    def pump_err() -> None:
        for line in proc.stderr:  # type: ignore[union-attr]
            err_chunks.append(redact(line))
            del err_chunks[:-50]

    threads = [threading.Thread(target=pump_out, daemon=True), threading.Thread(target=pump_err, daemon=True)]
    for t in threads:
        t.start()
    deadline = start + timeout_s
    try:
        while proc.poll() is None:
            if cancel is not None and cancel.is_set():
                r.cancelled = True
                _kill(proc)
                break
            if time.monotonic() >= deadline:
                r.timed_out = True
                _kill(proc)
                break
            if r.browser_used and not r.stalled and time.monotonic() - r.last_event_t > idle_s:
                r.stalled = f"no progress for {idle_s:g} s"
            if r.stalled:
                _kill(proc)
                break
            time.sleep(0.1)
    except BaseException:  # an interrupt (e.g. a second Ctrl-C) must not orphan the claude process group
        _kill(proc)
        raise
    proc.wait()
    for t in threads:
        t.join(timeout=5)
    r.exit_code = proc.returncode
    r.stderr_tail = "".join(err_chunks)[-2000:]
    r.duration_s = time.monotonic() - start
    return r


def _kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
