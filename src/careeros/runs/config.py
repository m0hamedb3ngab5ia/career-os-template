"""`pipeline.yaml: runs` (budgets, ranking, stop rules) and `llm` (the headless command), with defaults.

Every default here is the "(Recommended)" value documented in examples/config/pipeline.yaml; a test keeps the
two in step. Malformed values raise ConfigError (fail closed: an unattended run never guesses a budget).
"""
from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from careeros.config import ConfigError

KINDS = ("score", "prepare", "apply")
BATCH_KINDS = ("score", "prepare")  # ranked batches; `apply` runs one explicit job only (never scheduled)
PRESET_NAMES = ("small", "medium", "large", "max", "custom")
RECOMMENDED_PRESET = "medium"
BUDGET_KEYS = ("max_score_jobs", "max_prepare_jobs", "max_minutes")
DEFAULT_PRESETS: dict[str, dict[str, int]] = {
    "small": {"max_score_jobs": 10, "max_prepare_jobs": 2, "max_minutes": 30},
    "medium": {"max_score_jobs": 25, "max_prepare_jobs": 5, "max_minutes": 90},
    "large": {"max_score_jobs": 50, "max_prepare_jobs": 10, "max_minutes": 180},
    "max": {"max_score_jobs": 150, "max_prepare_jobs": 25, "max_minutes": 480},
}
DEFAULT_RANKING: dict[str, float] = {
    "age_bucket_days": 1,     # freshness first: newest post day first, the weighted score below orders within a day
    "urgent_post_days": 3,    # Today / digest flag a posting younger than this as urgent
    "freshness_weight": 60,   # full weight for postings younger than fresh_hours, then linear down to 0
    "fresh_hours": 48,
    "stale_days": 30,
    "dream_bonus": 25,
    "deadline_bonus": 15,     # posting closes within deadline_days
    "deadline_days": 7,
    "fit_weight": 0.5,        # prepare runs only: points per fit point (fit 80 -> +40)
    "retry_bonus": 30,
    "fresh_boost": 20,        # REQ-161: extra points for a posting younger than fresh_boost_hours (0 = off)
    "fresh_boost_hours": 72,
    "referral_weight": 15,    # prepare runs only: points per extra 1x of referral odds (weak tie ~+15)        # a job that failed once goes near the front of the next run
}
DEFAULT_TIMEOUTS: dict[str, float] = {"score": 10, "prepare": 45, "apply": 30, "inbox_sync": 20}
TIMEOUT_KINDS = ("score", "prepare", "apply", "inbox_sync")
# Verified against `claude --help` (Claude Code 2.1): -p prints and exits; stream-json needs --verbose and ends
# with one `result` event; dontAsk denies any tool not in --allowedTools instead of prompting (nobody is there).
DEFAULT_HEADLESS_CMD: list[str] = ["claude", "-p", "--output-format", "stream-json", "--verbose",
                                   "--permission-mode", "dontAsk"]
# REQ-158: the agent CLI `careeros run` drives (`llm.cli`). Claude Code is the tested path; the others are built from
# their docs (2026-11): `codex exec` is non-interactive, --json streams JSONL, workspace-write lets skills write
# files in the repo (no network, no per-tool allowlist). Gemini has no per-tool allowlist on the CLI (--allowed-tools
# is deprecated for its policy engine): auto_edit approves file edits only, so shell commands need a policy rule.
CLI_CMDS: dict[str, list[str]] = {
    "claude": DEFAULT_HEADLESS_CMD,
    "codex": ["codex", "exec", "--json", "--sandbox", "workspace-write"],
    "gemini": ["gemini", "--output-format", "stream-json", "--approval-mode", "auto_edit"],
}
DEFAULT_ALLOWED_TOOLS: list[str] = [
    "Read", "Write", "Edit", "Glob", "Grep",
    "Bash(.venv/bin/careeros *)", "Bash(.venv/bin/python *)", "Bash(date *)",
]
# Prompt injection (REQ-108, DEC-005): web tools are dropped from llm.allowed_tools for every kind; only prepare
# gets WebSearch plus WebFetch scoped to the company's domains (the runner passes those per job).
WEB_TOOLS = ("WebSearch", "WebFetch")
# Extra tools per run kind, on top of llm.allowed_tools: apply-job drives Chrome through the MCP server.
KIND_TOOLS: dict[str, list[str]] = {"apply": ["mcp__claude-in-chrome__*"], "inbox_sync": ["mcp__claude-in-chrome__*"],
                                     "prepare": ["WebSearch"]}
# Kinds whose skill needs less than llm.allowed_tools get exactly this list instead (samples and résumés can carry
# third-party text, so no python and no writes outside what the skill produces).
ANNOTATION_TOOLS = ["Read", "Bash(.venv/bin/careeros resume annotations *)",
                    "Bash(.venv/bin/careeros resume annotate *)", "Bash(.venv/bin/careeros resume annotate-reply *)",
                    "Bash(.venv/bin/careeros resume list *)"]  # list: review-resume's no-structured-draft fallback
KIND_ONLY_TOOLS: dict[str, list[str]] = {
    "learn_voice": ["Read", "Glob", "Grep", "Edit(profile/voice/**)"],
    "extract_master": ["Read", "Write", "Bash(.venv/bin/careeros *)"],
    # DEC-016: review/edit runs only read and write annotations through the CLI; no Write = no direct draft edit
    # (`annotate *` needs the space, so it does not match `annotate-reply`; chained commands are refused under dontAsk)
    "review": ANNOTATION_TOOLS,
    # only edit: its input is the candidate's own comment. A review run reads an uploaded file, third-party text
    # that must never become a standing rule.
    "resume_edit": [*ANNOTATION_TOOLS, "Bash(.venv/bin/careeros resume rule-add *)"],
}
# Extra CLI flags per run kind: headless `claude -p` loads the claude-in-chrome MCP only with --chrome.
# inbox_sync reads Gmail in the candidate's signed-in Chrome (read-only), not through the Gmail MCP connector.
KIND_FLAGS: dict[str, list[str]] = {"apply": ["--chrome"], "inbox_sync": ["--chrome"]}
DEFAULT_USAGE_LIMIT_PATTERNS = [r"usage limit", r"hit your limit", r"limit reached", r"rate.?limit",
                                r"out of (extra )?usage", r"quota"]
DEFAULT_AUTH_PATTERNS = [r"/login", r"not logged in", r"invalid api key", r"oauth token", r"authenticat",
                         r"unauthori[sz]ed", r"credentials? (expired|missing|invalid)"]
RUN_KEYS = ("preset", "presets", "custom", "job_timeout_minutes", "max_consecutive_failures", "stop_on_timeout",
            "preflight_doctor", "ranking", "required_mcp_servers", "usage_limit_patterns", "auth_patterns",
            "retry", "prepare", "auto_submit", "job_lock_minutes", "on_usage_limit", "scout_waits_for_batch",
            "lock_wait_s", "parallel", "stuck")
PARALLEL_KINDS = ("score", "prepare")  # prepare: never two jobs of one company at once; apply is one job
# What a run does when Claude reports the subscription usage limit (careeros.runs.service):
# stop (Recommended) = stop, the next scheduled run tries again; pause = stop and pause all runs until you resume.
ON_USAGE_LIMIT = ("stop", "pause")


@dataclass
class Budget:
    preset: str
    max_jobs: int
    max_minutes: float

    def to_dict(self) -> dict[str, Any]:
        return {"preset": self.preset, "max_jobs": self.max_jobs, "max_minutes": self.max_minutes}


@dataclass
class RunsConfig:
    preset: str = RECOMMENDED_PRESET
    presets: dict[str, dict[str, int]] = field(default_factory=lambda: deepcopy(DEFAULT_PRESETS))
    job_timeout_minutes: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_TIMEOUTS))
    max_consecutive_failures: int = 3
    stop_on_timeout: bool = True
    preflight_doctor: bool = True
    job_lock_minutes: float = 120
    # scout / prune started while a batch holds data/runs/runner.lock: wait up to lock_wait_s (True, Recommended)
    # or refuse at once (False). See careeros.runs.locks.pipeline_lock.
    scout_waits_for_batch: bool = True
    lock_wait_s: float = 300
    on_usage_limit: str = "stop"
    ranking: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_RANKING))
    required_mcp_servers: list[str] = field(default_factory=list)
    usage_limit_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_USAGE_LIMIT_PATTERNS))
    auth_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_AUTH_PATTERNS))
    headless_cmd: list[str] = field(default_factory=lambda: list(DEFAULT_HEADLESS_CMD))
    allowed_tools: list[str] = field(default_factory=lambda: list(DEFAULT_ALLOWED_TOOLS))
    model: str | None = None
    models: dict[str, str] = field(default_factory=dict)  # llm.models: model per run kind, wins over model_hint
    cli: str = "claude"
    scoring: dict[str, int] = field(default_factory=dict)  # pipeline.yaml: scoring (runs/scoring.py, REQ-134/135)
    parallel: dict[str, int] = field(default_factory=lambda: {"score": 1, "prepare": 1})  # runs.parallel: jobs at once per kind
    raw: dict[str, Any] = field(default_factory=dict)


def _err(msg: str) -> ConfigError:
    return ConfigError(f"config/pipeline.yaml: {msg} (see examples/config/pipeline.yaml)")


def _num(v: Any, where: str, *, ge: float | None = None, gt: float | None = None, whole: bool = False) -> Any:
    ok = isinstance(v, (int, float)) and not isinstance(v, bool)
    if ok and whole:
        ok = float(v).is_integer()
    if ok and ge is not None:
        ok = v >= ge
    if ok and gt is not None:
        ok = v > gt
    if not ok:
        bound = f">= {ge}" if ge is not None else f"> {gt}"
        raise _err(f"{where} must be {'a whole number' if whole else 'a number'} {bound}, got {v!r}")
    return int(v) if whole else v


def _bool(v: Any, where: str) -> bool:
    if not isinstance(v, bool):
        raise _err(f"{where} must be true or false, got {v!r}")
    return v


def _str_list(v: Any, where: str) -> list[str]:
    if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
        raise _err(f"{where} must be a list of strings")
    return list(v)


def _patterns(v: Any, where: str) -> list[str]:
    out = _str_list(v, where)
    for p in out:
        try:
            re.compile(p, re.I)
        except re.error as e:
            raise _err(f"{where}: {p!r} is not a valid regex ({e})") from None
    return out


def _budget_block(raw: Any, where: str, base: dict[str, int]) -> dict[str, int]:
    if not isinstance(raw, dict):
        raise _err(f"{where} must be a mapping of {', '.join(BUDGET_KEYS)}")
    out = dict(base)
    for k, v in raw.items():
        if k not in BUDGET_KEYS:
            raise _err(f"{where}: unknown key {k!r}; valid: {', '.join(BUDGET_KEYS)}")
        out[k] = _num(v, f"{where}.{k}", gt=0) if k == "max_minutes" else _num(v, f"{where}.{k}", ge=1, whole=True)
    return out


def load_runs_config(settings: Any) -> RunsConfig:
    pipeline = getattr(settings, "pipeline", None) or {}
    raw = pipeline.get("runs")
    raw = {} if raw is None else raw
    if not isinstance(raw, dict):
        raise _err("runs must be a mapping")
    for k in raw:
        if k not in RUN_KEYS:
            raise _err(f"runs: unknown key {k!r}")
    cfg = RunsConfig(raw=raw)
    presets = raw.get("presets") or {}
    if not isinstance(presets, dict):
        raise _err("runs.presets must be a mapping")
    for name, block in presets.items():
        if name not in DEFAULT_PRESETS:
            raise _err(f"runs.presets: unknown preset {name!r}; valid: {', '.join(DEFAULT_PRESETS)} "
                       "(put your own numbers under runs.custom)")
        cfg.presets[name] = _budget_block(block or {}, f"runs.presets.{name}", DEFAULT_PRESETS[name])
    cfg.presets["custom"] = _budget_block(raw.get("custom") or {}, "runs.custom", cfg.presets[RECOMMENDED_PRESET])
    preset = raw.get("preset", RECOMMENDED_PRESET)
    if preset not in PRESET_NAMES:
        raise _err(f"runs.preset must be one of {' | '.join(PRESET_NAMES)}, got {preset!r}")
    cfg.preset = preset
    timeouts = raw.get("job_timeout_minutes") or {}
    if not isinstance(timeouts, dict):
        raise _err("runs.job_timeout_minutes must be a mapping {score: N, prepare: N, apply: N, inbox_sync: N}")
    for k, v in timeouts.items():
        if k not in TIMEOUT_KINDS:
            raise _err(f"runs.job_timeout_minutes: unknown kind {k!r}; valid: {', '.join(TIMEOUT_KINDS)}")
        cfg.job_timeout_minutes[k] = _num(v, f"runs.job_timeout_minutes.{k}", gt=0)
    if "max_consecutive_failures" in raw:
        cfg.max_consecutive_failures = _num(raw["max_consecutive_failures"], "runs.max_consecutive_failures",
                                            ge=1, whole=True)
    if "job_lock_minutes" in raw:
        cfg.job_lock_minutes = _num(raw["job_lock_minutes"], "runs.job_lock_minutes", gt=0)
    if "on_usage_limit" in raw:
        if raw["on_usage_limit"] not in ON_USAGE_LIMIT:
            raise _err(f"runs.on_usage_limit must be one of {' | '.join(ON_USAGE_LIMIT)}, got {raw['on_usage_limit']!r}")
        cfg.on_usage_limit = raw["on_usage_limit"]
    if "lock_wait_s" in raw:
        cfg.lock_wait_s = _num(raw["lock_wait_s"], "runs.lock_wait_s", ge=0)
    par = raw.get("parallel") or {}
    if not isinstance(par, dict):
        raise _err("runs.parallel must be a mapping {score: N, prepare: N}")
    for k, v in par.items():
        if k not in PARALLEL_KINDS:
            raise _err(f"runs.parallel: unknown kind {k!r}; valid: {', '.join(PARALLEL_KINDS)}")
        cfg.parallel[k] = int(_num(v, f"runs.parallel.{k}", ge=1, whole=True))
    for key in ("stop_on_timeout", "preflight_doctor", "scout_waits_for_batch"):
        if key in raw:
            setattr(cfg, key, _bool(raw[key], f"runs.{key}"))
    ranking = raw.get("ranking") or {}
    if not isinstance(ranking, dict):
        raise _err("runs.ranking must be a mapping")
    for k, v in ranking.items():
        if k not in DEFAULT_RANKING:
            raise _err(f"runs.ranking: unknown key {k!r}; valid: {', '.join(DEFAULT_RANKING)}")
        cfg.ranking[k] = _num(v, f"runs.ranking.{k}", ge=0)
    if "required_mcp_servers" in raw:
        cfg.required_mcp_servers = _str_list(raw["required_mcp_servers"] or [], "runs.required_mcp_servers")
    for key in ("usage_limit_patterns", "auth_patterns"):
        if key in raw:
            setattr(cfg, key, _patterns(raw[key], f"runs.{key}"))
    llm = pipeline.get("llm") or {}
    if not isinstance(llm, dict):
        raise _err("llm must be a mapping")
    cfg.cli = str(llm.get("cli") or "claude")
    if cfg.cli not in CLI_CMDS:
        raise _err(f"llm.cli must be one of {', '.join(CLI_CMDS)}, got {cfg.cli!r}")
    cfg.headless_cmd = list(CLI_CMDS[cfg.cli])
    if "headless_cmd" in llm:
        cfg.headless_cmd = _str_list(llm["headless_cmd"], "llm.headless_cmd")
        if cfg.headless_cmd and Path(cfg.headless_cmd[0]).name != cfg.cli:
            raise _err(f"llm.headless_cmd runs {cfg.headless_cmd[0]!r} but llm.cli is {cfg.cli!r}: "
                       "delete llm.headless_cmd (each cli has a default) or make them match")
    if "allowed_tools" in llm:
        cfg.allowed_tools = _str_list(llm["allowed_tools"], "llm.allowed_tools")
    model = llm.get("model_hint")
    if model is not None and not isinstance(model, str):
        raise _err("llm.model_hint must be a model name or null")
    cfg.model = model or None
    models = llm.get("models") or {}
    if not isinstance(models, dict) or not all(k in TIMEOUT_KINDS and isinstance(v, str) for k, v in models.items()):
        raise _err(f"llm.models must map a run kind ({', '.join(TIMEOUT_KINDS)}) to a model name")
    cfg.models = models
    from careeros.runs.policy import AutoSubmitPolicy, load_prepare_config, load_retry_config
    from careeros.runs.scoring import load_scoring_config
    from careeros.runs.stuck import load_config as load_stuck_config

    cfg.scoring = load_scoring_config(pipeline.get("scoring"))

    load_retry_config(raw)
    load_stuck_config(raw)
    load_prepare_config(raw)
    AutoSubmitPolicy.from_config(raw)
    return cfg


def allowed_tools_for(cfg: "RunsConfig", kind: str | None, extra_tools: list[str] | tuple = ()) -> list[str]:
    """`llm.allowed_tools` minus web tools, plus the kind's extras (KIND_TOOLS) and `extra_tools`, no duplicates."""
    base = KIND_ONLY_TOOLS.get(kind or "") or [t for t in cfg.allowed_tools if t.split("(")[0] not in WEB_TOOLS]
    return list(dict.fromkeys([*base, *KIND_TOOLS.get(kind or "", []), *extra_tools]))


def budget_for(cfg: RunsConfig, kind: str, preset: str | None = None, max_jobs: int | None = None,
               max_minutes: float | None = None) -> Budget:
    """The budget for one run: the preset (config default unless given), then CLI overrides. ValueError on bad input."""
    if kind not in KINDS:
        raise ValueError(f"unknown run kind {kind!r}")
    name = preset or cfg.preset
    if name not in cfg.presets:
        raise ValueError(f"unknown preset {name!r}; valid: {' | '.join(PRESET_NAMES)}")
    block = cfg.presets[name]
    jobs = block.get(f"max_{kind}_jobs", 1) if max_jobs is None else max_jobs  # apply: one job, no preset key
    minutes = block["max_minutes"] if max_minutes is None else max_minutes
    if not isinstance(jobs, int) or jobs < 1:
        raise ValueError(f"--max-jobs must be >= 1, got {jobs!r}")
    if not isinstance(minutes, (int, float)) or minutes <= 0:
        raise ValueError(f"--max-minutes must be > 0, got {minutes!r}")
    return Budget(name, jobs, minutes)


def ranking_or_default(settings: Any) -> dict[str, float]:
    """`runs.ranking` for display code (Today, digest): a broken runs config never breaks them, defaults then."""
    try:
        return load_runs_config(settings).ranking
    except ConfigError:
        return dict(DEFAULT_RANKING)
