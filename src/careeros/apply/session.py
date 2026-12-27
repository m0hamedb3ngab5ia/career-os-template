"""ApplySession: the record of one apply attempt. Pure Python, no browser calls.

    from careeros.apply.session import ApplySession

    s = ApplySession.start(job_id="a1b2c3d4e5f6", ats="greenhouse", apply_url=url)
    s.step("open_tab", ok=True, note=url)
    s.shot(s.screenshot_dir(job_dir) / "01_form.png")
    s.record_field("First name", "Alex", "standard")
    s.finish("submitted")
    s.save(job_dir)          # -> data/jobs/<id>/apply_session.json, appends to log.md

Outcomes: submitted | needs_review | blocked | failed.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

Outcome = Literal["submitted", "staged", "needs_review", "blocked", "failed"]
OUTCOMES: tuple[str, ...] = ("submitted", "staged", "needs_review", "blocked", "failed")

SESSION_FILE = "apply_session.json"
ATTEMPTS_FILE = "attempts.jsonl"  # one line per saved session: the retro's apply-attempt log (no values)
LOG_FILE = "log.md"
SCREENSHOT_DIR = "screenshots"


REDACTED = "<redacted>"

# Labels whose values are secrets: never written to apply_session.json or a snapshot manifest.
_SECRET_LABEL = re.compile(
    r"pass(word|wd|code|phrase)|\botp\b|one[- ]?time|verification|verify|security (code|question|answer)"
    r"|\b(2fa|mfa|pin)\b|token|secret|api[ _-]?key|auth(entication|orization)? code|access code",
    re.IGNORECASE)
# Any other "...code" label is treated as a secret unless it is one of these ordinary codes.
_CODE = re.compile(r"\bcodes?\b", re.IGNORECASE)
_ORDINARY_CODE = re.compile(
    r"\b(zip|postal|post|country|area|dial(ing)?|phone|promo(tion(al)?)?|referral|discount|coupon|source"
    r"|currency|language|state|province|region)\b", re.IGNORECASE)


def is_secret_label(label: str) -> bool:
    """True when a form label asks for a password, one-time/verification code, security answer or key."""
    text = str(label or "")
    if _SECRET_LABEL.search(text):
        return True
    return bool(_CODE.search(text)) and not _ORDINARY_CODE.search(text)


def redact_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Copy of an entered-value record with the value replaced by `<redacted>` when its label is a secret."""
    out = dict(entry)
    if is_secret_label(out.get("label", "")):
        out["value"] = REDACTED
    return out


# Page text after submit that means the ATS's bot check rejected it (Lever hCaptcha: "There was an error verifying
# your application"): a bot_detection hand-off, never a silent needs_review or a second click.
_BOT_TEXT = re.compile(r"error verifying your application|verify (that )?you are (a )?human|are you a robot|"
                       r"checking your browser|unusual traffic|press and hold", re.I)


def bot_text_type(text: str) -> str | None:
    """`verify_human_text` when page text shows a bot/verification rejection, else None."""
    return "verify_human_text" if _BOT_TEXT.search(text or "") else None


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass
class ApplySession:
    job_id: str
    ats: str
    started: str = field(default_factory=_now)
    finished: str | None = None
    apply_url: str = ""
    tier: str | None = None
    auto_submit: bool = False
    steps: list[dict[str, Any]] = field(default_factory=list)
    screenshots: list[str] = field(default_factory=list)
    outcome: str | None = None
    reason: str = ""
    submit_clicked: bool = False
    action_item: dict[str, Any] | None = None
    resume_version: str | None = None
    confirmation_text: str | None = None
    submit_approval: str | None = None  # the user's verbatim per-job "submit" (approve_submit), never implied
    entered: list[dict[str, Any]] = field(default_factory=list)

    # --- construction ---------------------------------------------------------------

    @classmethod
    def start(cls, job_id: str, ats: str, apply_url: str = "", tier: str | None = None,
              auto_submit: bool = False, resume_version: str | None = None) -> "ApplySession":
        return cls(job_id=job_id, ats=ats, apply_url=apply_url, tier=tier,
                   auto_submit=auto_submit, resume_version=resume_version)

    @classmethod
    def load(cls, job_dir: str | Path) -> "ApplySession | None":
        p = Path(job_dir) / SESSION_FILE
        if not p.exists():
            return None
        d = json.loads(p.read_text(encoding="utf-8"))
        known = {k for k in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in d.items() if k in known})

    # --- recording --------------------------------------------------------------------

    def step(self, action: str, ok: bool = True, note: str = "") -> dict[str, Any]:
        entry = {"time": _now(), "action": action, "ok": bool(ok), "note": note}
        self.steps.append(entry)
        return entry

    def record_field(self, label: str, value: Any, source: str | None = None) -> dict[str, Any]:
        """Remember a value typed or picked into the form (kept in the as-submitted snapshot).

        Secrets are never kept: a label matching `is_secret_label` stores `<redacted>` instead of the value.
        """
        entry = redact_entry({"label": label, "value": value, "source": source})
        self.entered.append(entry)
        return entry

    def shot(self, path: str | Path) -> str:
        p = str(path)
        self.screenshots.append(p)
        return p

    def approve_submit(self, words: str) -> None:
        """Record the user's explicit per-job Submit (their verbatim words) as a `user_approval` step. It allows
        the one click `mark_submit_clicked` guards, for this session only; every other check there still holds.
        Raises ValueError on empty words."""
        words = (words or "").strip()
        if not words:
            raise ValueError("approve_submit needs the user's verbatim words")
        self.submit_approval = words
        self.step("user_approval", ok=True, note=words)

    def mark_submit_clicked(self, job_dir: str | Path) -> None:
        """Call right before clicking submit. Persists `submit_clicked` to `job_dir/apply_session.json`
        first, so a crash after the click can never lead to a second one (see `already_submitted`).

        Raises RuntimeError when submit was already clicked (this session or any earlier one for the job)
        or this session may neither auto-submit nor holds the user's approval (`approve_submit`), or when QA fails
        on the files as they are now, today's cap is reached or the company gate blocks (`submit.recheck`).
        """
        if self.submit_clicked or self.already_submitted(job_dir):
            raise RuntimeError(f"refusing to click submit for {self.job_id}: submit already clicked")
        if not self.can_click_submit():
            raise RuntimeError(f"refusing to click submit for {self.job_id}: auto_submit is off for this session")
        checks = [st for st in self.steps if st["action"] == "complete_check"]
        if checks and not checks[-1]["ok"]:
            raise RuntimeError(f"refusing to click submit for {self.job_id}: {checks[-1]['note']}")
        from careeros.apply import submit  # imports this module

        try:
            submit.recheck(job_dir)
        except submit.Refused as e:
            raise RuntimeError(f"refusing to click submit for {self.job_id}: {e.reason}") from e
        self.submit_clicked = True
        self.step("submit_click", ok=True, note="submit clicked once")
        self._write(Path(job_dir))

    def check_complete(self, fields: list[dict[str, Any]], answers_path: str | Path,
                       company: str | None = None) -> list[str]:
        """Labels left empty although a stored answer fits them (EEO via `select_eeo_option`, else a standard
        answer, picked from `options` when given). Required or not: an optional EEO select with a stored answer
        counts. `fields` = what the page shows after the fill: [{label, value, options?}]. Records a
        `complete_check` step; a failing one blocks `mark_submit_clicked` until a re-check passes."""
        from careeros.apply.gh_schema import pick_option
        from careeros.apply.questions import (answer_for, answer_prefer, eeo_field_for_label, load_eeo_answers,
                                              select_eeo_option)
        eeo, missing = load_eeo_answers(answers_path), []
        for f in fields:
            if f.get("value") not in (None, "", []):
                continue
            label, opts = str(f.get("label") or ""), f.get("options") or []
            if key := eeo_field_for_label(label):
                fits = bool(opts) and select_eeo_option(key, opts, eeo) is not None
            else:
                hit = answer_for(label, answers_path, required=bool(f.get("required")), company=company)
                fits = bool(hit and hit[1] not in (None, "", [])) and (  # "" = leave blank on purpose
                    not opts or pick_option(opts, hit[1], answer_prefer(label, answers_path, company)) is not None)
            if fits:
                missing.append(label)
        self.step("complete_check", ok=not missing,
                  note=f"stored answer not filled: {'; '.join(missing)}" if missing else "every answerable field filled")
        return missing

    @classmethod
    def already_submitted(cls, job_dir: str | Path) -> bool:
        """True when any earlier session for this job dir recorded a submit click (never click again)."""
        prev = cls.load(job_dir)
        return bool(prev and prev.submit_clicked)

    def can_click_submit(self) -> bool:
        return (self.auto_submit or bool(self.submit_approval)) and not self.submit_clicked

    def finish(self, outcome: str, reason: str = "", action_item: dict[str, Any] | None = None,
               confirmation_text: str | None = None) -> None:
        if outcome not in OUTCOMES:
            raise ValueError(f"outcome must be one of {OUTCOMES}, got {outcome!r}")
        self.outcome = outcome
        self.reason = reason
        self.finished = _now()
        if action_item is not None:
            self.action_item = action_item
        if confirmation_text is not None:
            self.confirmation_text = confirmation_text
        self.step("finish", ok=outcome == "submitted", note=f"{outcome}: {reason}".rstrip(": "))

    # --- paths ------------------------------------------------------------------------

    @staticmethod
    def screenshot_dir(job_dir: str | Path) -> Path:
        d = Path(job_dir) / SCREENSHOT_DIR
        d.mkdir(parents=True, exist_ok=True)
        return d

    def next_screenshot_path(self, job_dir: str | Path, label: str) -> Path:
        n = len(self.screenshots) + 1
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in label)[:40]
        return self.screenshot_dir(job_dir) / f"{n:02d}_{safe}.png"

    # --- persistence --------------------------------------------------------------------

    @property
    def status(self) -> str:
        """Tracker status implied by the outcome."""
        return {"submitted": "applied", "staged": "needs_review", "needs_review": "needs_review",
                "blocked": "needs_review", "failed": "needs_review"}.get(self.outcome or "", "needs_review")

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["entered"] = [redact_entry(e) if isinstance(e, dict) else e for e in d["entered"]]
        d["status"] = self.status
        d["n_steps"] = len(self.steps)
        d["failed_steps"] = [s for s in self.steps if not s["ok"]]
        return d

    def _write(self, jd: Path) -> Path:
        jd.mkdir(parents=True, exist_ok=True)
        if not self.submit_clicked and self.already_submitted(jd):
            self.submit_clicked = True  # a later session never resets an earlier click (never click twice)
        p = jd / SESSION_FILE
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
        return p

    def save(self, job_dir: str | Path) -> Path:
        jd = Path(job_dir)
        p = self._write(jd)
        self._append_log(jd)
        self._append_attempt(jd)
        return p

    def attempt_record(self) -> dict[str, Any]:
        """Telemetry for this attempt: outcome, reason class, duration, failed step names. Never values, notes
        or URLs (a note can quote a typed value)."""
        def _t(v: str | None) -> datetime | None:
            try:
                return datetime.fromisoformat(v) if v else None
            except ValueError:
                return None
        a, b = _t(self.started), _t(self.finished)
        failed = [str(s.get("action")) for s in self.steps if not s.get("ok") and s.get("action") != "finish"]
        return {"at": self.finished or _now(), "job_id": self.job_id, "ats": self.ats, "source": "chrome",
                "outcome": self.outcome or "in_progress", "reason": (self.reason or "").split(":")[0].strip()[:40],
                "duration_s": int((b - a).total_seconds()) if a and b and bool(a.tzinfo) == bool(b.tzinfo) else None,
                "steps": len(self.steps),
                "failed_steps": failed, "verify_errors": max(
                    sum(1 for x in failed if "verif" in x or "valid" in x),
                    int(any(k in (self.reason or "").split(":")[0].lower() for k in ("verif", "valid")))),
                "submit_clicked": self.submit_clicked, "confirmed": bool(self.confirmation_text)}

    def _append_attempt(self, jd: Path) -> None:
        try:  # telemetry never breaks the end of an apply run
            with (jd / ATTEMPTS_FILE).open("a", encoding="utf-8") as f:
                f.write(json.dumps(self.attempt_record()) + "\n")
        except (OSError, TypeError, ValueError):
            pass

    def _append_log(self, jd: Path) -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        outcome = self.outcome or "in_progress"
        shots = f", {len(self.screenshots)} screenshot(s)" if self.screenshots else ""
        line = f"- {ts} [applier] {self.ats} session {outcome}: {self.reason or 'ok'} ({len(self.steps)} steps{shots})"
        if self.action_item:
            line += f"; action item: {self.action_item.get('type', 'other')} - {self.action_item.get('what', '')}"
        with (jd / LOG_FILE).open("a", encoding="utf-8") as f:
            f.write(line + "\n")

    def result_line(self) -> str:
        """The `RESULT: {...}` line the apply-job skill prints last."""
        return "RESULT: " + json.dumps({
            "job_id": self.job_id, "ats": self.ats, "outcome": self.outcome, "status": self.status,
            "reason": self.reason, "submit_clicked": self.submit_clicked,
            "screenshots": self.screenshots, "action_item": self.action_item,
            "resume_version": self.resume_version,
        }, ensure_ascii=False)
