"""Email digest to the candidate's OWN address (REQ-155, DEC-026). Never mails anyone else. The SMTP app password
lives only in the macOS Keychain (service `careeros-smtp`, account = the address); it is read at send time and never
written to a file, log or argv we control. Sender and keychain are injectable so tests touch neither."""
from __future__ import annotations

import colorsys
import hashlib
import html as _html
import json
import re
import smtplib
import subprocess
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from typing import Any, Callable

from careeros import pay
from careeros.company_policy import SUBMITTED
from careeros.config import Settings
from careeros.follow_ups import APPLIED, OUTREACH, OUTREACH14, REACH, TYPE as FOLLOW, _outreach_wait
from careeros.high_odds import REACH_FIRST, WHY
from careeros.runs.store import RunStore
from careeros.store import Store
from careeros.tracker import Tracker

SERVICE = "careeros-smtp"


class NotifyError(RuntimeError):
    pass


def config(s: Settings) -> dict[str, Any]:
    c = s.pipeline.get("notify") or {}
    return {"enabled": bool(c.get("enabled", False)), "email": c.get("email") or None,
            "send_at": str(c.get("send_at") or "08:00"), "smtp_host": c.get("smtp_host") or "smtp.gmail.com",
            "smtp_port": int(c.get("smtp_port") or 587),
            "digest": str(c.get("digest") or "daily").lower(), "weekly_day": str(c.get("weekly_day") or "mon")[:3].lower(),
            "urgent": bool(c.get("urgent", True)),
            "every_days": max(0, int(c.get("every_days") or 0)),
            "section_max": max(1, int(c.get("section_max") or 5)),
            "deadline_days": max(0, int(c.get("deadline_days") if c.get("deadline_days") is not None else 7)),
            "moved_forward_days": max(0, int(c.get("moved_forward_days") if c.get("moved_forward_days") is not None else 7)),
            "prompts": {**PROMPTS, **{k: str(v) for k, v in (c.get("prompts") or {}).items() if v is not None}}}


# Paste-prompts (notify.prompts overrides any key). The candidate copies one into a Claude chat in this repo; the
# `career-os digest:` prefix tells Claude (CLAUDE.md) to do the task with the normal gates, then close the items.
PROMPTS = {"prefix": "career-os digest:",
           "send_followup": "send the {followup} follow-up for {title} at {company} (job {job}). Show it first, send on my yes.",
           "draft_followup": "draft follow-ups for {title} at {company} (job {job}).",
           "draft_outreach": "find contacts and draft outreach for {title} at {company} (job {job}).",
           "apply": "prepare {title} at {company} (job {job}) and stage it for my review.",
           "reach_first": "show my applied jobs with no outreach yet and draft notes for the best ones.",
           "review": "walk me through each application ready for review; I approve, skip or submit each one.",
           "qa_fail": "fix the QA failures.",
           "question": "answer my form questions.",
           "captcha": "resume the application after the CAPTCHA.",
           "salary": "save my salary answer.",
           "profile_gap": "fill my profile gaps.",
           "referral": "draft the referral asks.",
           "referral_ready": "my referral came through: help me submit it, then mark it applied.",
           "send_email": "show the emails to send.",
           "deadline": "help me finish this before it is due: {what}",
           "moved": "help me prepare for the {stage} with {company} for {title} (job {job}).",
           "other": "walk me through these tasks."}
# Item ids never go in the email (user 2026-12-14: a 133-id wall): the close step names the job or the item type
# and the `careeros action list` filter that finds them. A user template may still ask for {items}.
_DONE_JOB = " Mark its open action items done only once each is resolved (`careeros action list --job {job}` lists them)."
_DONE_ONE = (' Mark the open {group} action item "{what}" done only once it is resolved '
             "(`careeros action list --type {group}` lists it).")
_DONE_TYPE = (" Mark each open {group} action item done only once it is resolved "
              "(`careeros action list --type {group}` lists them).")

# Subject prefixes: stable so Gmail filters can label them (OS/Career, OS/Career-Telemetry).
JOBS = "career-os \u00b7 Jobs"
TELEMETRY = "career-os \u00b7 Telemetry"


def _prompt(c: dict[str, Any], key: str, items: list[str] = (), group: str = "other", **kw: Any) -> str:
    """One pasteable line. A user template with an unknown {field} falls back to the default for that key."""
    kw = {"items": ", ".join(items), "title": "", "company": "", "job": "", "followup": "", "group": group, **kw}
    kw.setdefault("what", "")
    ps = c.get("prompts") or PROMPTS
    tpl = ps.get(key, ps.get("other", PROMPTS["other"]))
    try:
        body = tpl.format(**kw)
    except (KeyError, IndexError, ValueError, AttributeError):
        tpl = PROMPTS.get(key, PROMPTS["other"])
        body = tpl.format(**kw)
    if items and "{items}" not in tpl:
        one = len(items) == 1 and kw["what"]
        body += (_DONE_JOB if kw["job"] else _DONE_ONE if one else _DONE_TYPE).format(**kw)
    return f"{ps.get('prefix', PROMPTS['prefix'])} {body}".strip()


def keychain_password(email: str) -> str:
    r = subprocess.run(["security", "find-generic-password", "-s", SERVICE, "-a", email, "-w"],
                       capture_output=True, text=True)
    if r.returncode != 0 or not r.stdout.strip():
        raise NotifyError("no app password in the Keychain; run `careeros notify setup`")
    return r.stdout.strip()


def store_password(email: str) -> None:
    """`security` prompts for the password itself on the terminal: it never passes through this process or argv."""
    r = subprocess.run(["security", "add-generic-password", "-U", "-s", SERVICE, "-a", email, "-w"])
    if r.returncode != 0:
        raise NotifyError("could not save the password to the Keychain")


def smtp_send(cfg: dict[str, Any], subject: str, body: str, password: str, html: str | None = None,
              headers: dict[str, str] | None = None) -> None:
    msg = EmailMessage()
    msg["From"] = msg["To"] = cfg["email"]
    msg["Subject"] = subject
    for k, v in (headers or {}).items():
        msg[k] = v
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    with smtplib.SMTP(cfg["smtp_host"], cfg["smtp_port"], timeout=30) as sm:
        sm.starttls()
        sm.login(cfg["email"], password)
        sm.send_message(msg)


def _day(v: Any) -> date | None:
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(str(v))
        return dt.astimezone().date() if dt.tzinfo else dt.date()  # UTC stamps → the local day `today` uses
    except ValueError:
        try:
            return datetime.fromisoformat(str(v)[:10]).date()
        except ValueError:
            return None


def _days(n: int) -> str:
    return f"{n} day" + ("" if n == 1 else "s")


def _kind(it: dict[str, Any]) -> str:
    return str(it.get("Detail") or "").split("\n")[0] if it.get("Type") == FOLLOW else ""


def _waiting_since(it: dict[str, Any], jobs: dict[str, dict[str, Any]], store: Store) -> date | None:
    from careeros.follow_ups import _outreach_wait

    jid, kind = str(it.get("JobID") or ""), _kind(it)
    if kind == REACH:   # the item is due the day it is raised, so count from the application, not the item
        return _day((jobs.get(jid) or {}).get("DateApplied")) or _day(it.get("Due")) or _day(it.get("Created"))
    if kind == OUTREACH:
        return _outreach_wait(store, jid)
    if kind == APPLIED:
        return _day((jobs.get(jid) or {}).get("DateApplied"))
    return _day(it.get("Created"))


@dataclass
class Row:
    title: str
    company: str = ""    # set = a job row (badge with initials, "Company · Location" line)
    location: str = ""
    url: str = ""
    note: str = ""       # status line: "Emailed Tom · 2 days, no reply"
    chips: list[str] = field(default_factory=list)   # small grey pills: "fit 87", "ready", "closes in 3 days"
    icon: str = ""       # badge symbol for a non-job row
    action: str = ""     # what to do next and where, for the candidate (the paste line below covers chat)
    prompt: str = ""     # exact text to paste into a Claude chat (PROMPTS); empty = nothing Claude can do
    when: str = ""       # "Sent 1 Dec (1 day ago) · due Tue 8 Dec (6 days left)": how late vs the last day


@dataclass
class Section:
    key: str
    heading: str
    rows: list[Row] = field(default_factory=list)
    note: str = ""
    ids: list[str] = field(default_factory=list)   # job ids listed (applied section): remembered so they are not repeated
    count: int = -1      # headline count (all of them, before the row cap); -1 = len(rows)
    more: int = 0        # rows hidden by `notify.section_max`
    subject: str = ""    # set = this section's own email subject (moved forward), wins over the counts


_PRE_APPLY = ("found", "scored", "queued", "prepared", "needs_review")


def _others(n: int) -> str:
    return f" \u00b7 +{n} other office" + ("" if n == 1 else "s") if n > 0 else ""


def _place(p: Any, s: Settings | None = None) -> str:
    """The office that matters to the candidate (`location.preferred` / `preferred_regions`, same parsing as the
    hard filters) plus "+N other offices"; no match: the first one."""
    from careeros.hard_filters import preferred_offices

    loc = (p.location or "").strip()
    hits, others = preferred_offices(s, loc) if s is not None and loc else ([], 0)
    if hits:
        loc = ", ".join(hits[:2]) + _others(others + max(0, len(hits) - 2))
    elif len(loc) > 40:   # multi-office strings: first place only
        loc = ", ".join(re.split(r"\s*[;|]\s*", loc)[0].split(", ")[:2]) + " and more"
    else:
        segs = [x.strip() for x in re.split(r"[;|]", loc) if x.strip()]
        loc = segs[0] + _others(len(segs) - 1) if segs else loc
    remote_ok = (s.targets.get("location") or {}).get("remote_ok", True) if s is not None else True
    if p.remote and remote_ok and "remote" not in loc.lower():
        return f"{loc} (remote)" if loc else "Remote"
    return loc


def _job_row(p: Any, *chips: str, note: str = "", s: Settings | None = None, action: str = "") -> Row:
    money = [pay.label(s, p.model_dump())] if s is not None and pay.enabled(s) else []
    return Row(p.title, p.company, _place(p, s), p.url, note, [c for c in chips if c] + money, action=action)


def _d(d: date) -> str:
    return f"{d.day} {d:%b}"


def _ago(n: int) -> str:
    return "today" if n <= 0 else f"{_days(n)} ago"


def today_url(s: Settings) -> str:
    from careeros.ui.config import load_ui_config

    c = load_ui_config(s)
    return f"http://{c.host}:{c.port}"


def _cap(sec: Section, n: int) -> Section:
    if sec.count < 0:
        sec.count = len(sec.rows)
    sec.more = max(0, len(sec.rows) - n)
    sec.rows = sec.rows[:n]
    return sec


def _short(text: str, n: int = 90) -> str:
    one = " ".join(str(text).split())
    return one if len(one) <= n else one[:n - 1].rsplit(" ", 1)[0].rstrip(".,;:- ") + "\u2026"


def _when(sent: date | None, due: date | None, today: date) -> str:
    """When it arrived and when it is due, so the candidate sees how long it has waited vs the last day."""
    out = [f"Sent {_d(sent)} ({_ago((today - sent).days)})"] if sent else []
    if due:
        n = (due - today).days
        out.append(f"due {due:%a} {_d(due)} (" + ("today" if n == 0 else f"{_days(n)} left" if n > 0 else f"{_days(-n)} late") + ")")
    else:
        out.append("no due date recorded")
    return " \u00b7 ".join(out)


def _in_days(n: int) -> str:
    return "today" if n == 0 else f"in {_days(n)}" if n > 0 else f"{_days(-n)} overdue"


def _json(path: Any) -> dict[str, Any]:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _documents(jd: Any, row: dict[str, Any], session: dict[str, Any]) -> list[str]:
    """The r\u00e9sum\u00e9 and cover letter that went with an application, as far as the job dir records it."""
    pick = _json(jd / "resume_choice.json")
    if pick.get("action") == "reuse" and pick.get("name"):
        resume = f"{pick['name']} v{pick.get('version')}"
    elif pick.get("action"):
        resume = "tailored for this job"
    else:
        resume = session.get("resume_version") or row.get("ResumeVersion") or ""
    fields = _json(jd / "fill_plan.json").get("fields")
    if fields:  # the form's own fields: a letter that was written is not always one the form took
        taken = any(f.get("value") and ("cover" in str(f.get("label")).lower() or "cover_letter" in str(f.get("value")))
                    for f in fields if isinstance(f, dict))
        letter = "cover letter attached" if taken else "no cover letter field on the form"
    else:
        letter = "cover letter written" if (jd / "cover_letter.txt").is_file() else "no cover letter"
    return [f"R\u00e9sum\u00e9: {resume}" if resume else "", letter]


def _left_blank(jd: Any, session: dict[str, Any]) -> str:
    """Fields the fill script left empty and no later step recorded (fill_summary.json)."""
    fill = _json(jd / "fill_summary.json")
    typed = {e.get("label") for e in session.get("entered") or [] if isinstance(e, dict)}
    labels = [f.get("label") for f in fill.get("failed") or [] if isinstance(f, dict)] + list(fill.get("skipped") or [])
    blank = list(dict.fromkeys(str(x) for x in labels if x and x not in typed and "(not on this form)" not in str(x)))
    more = f" +{len(blank) - 4}" if len(blank) > 4 else ""
    return f"left blank: {', '.join(blank[:4])}{more}" if blank else ""


def _applied_section(s: Settings, c: dict[str, Any], jobs: dict[str, dict[str, Any]], items: list[dict[str, Any]],
                     store: Store, today: date) -> Section:
    """What career-os submitted for the candidate since the last digest: submit clicked (apply_session.json) and the
    tracker says it went in. Applications made by hand, and clicks never confirmed, are not listed. Never capped."""
    state = _state(s)
    seen = set(state.get("applied_reported") or [])
    since = _day(state.get("last_sent")) or today - timedelta(days=c["every_days"] or (7 if c["digest"] == "weekly" else 1))
    found = []
    for jid, j in jobs.items():
        d = _day(j.get("DateApplied"))
        if jid in seen or str(j.get("Status")) not in SUBMITTED or not d or d < since:
            continue
        jd = store.job_dir(jid)
        session = _json(jd / "apply_session.json")
        if session.get("submit_clicked"):
            found.append((d, str(j.get("Company") or ""), jid, j, jd, session))
    rows = []
    for _, _, jid, j, jd, session in sorted(found, key=lambda x: (x[0], x[1], x[2]), reverse=True):
        p = store.load_posting(jid)
        tier = j.get("Override") if j.get("Override") in ("A", "B", "C") else j.get("Tier")
        todo = [str(i.get("What to do") or "") for i in items if str(i.get("JobID") or "") == jid
                and i.get("Type") != FOLLOW]
        note = " \u00b7 ".join(x for x in (*_documents(jd, j, session), _left_blank(jd, session)) if x)
        money = [pay.label(s, p.model_dump())] if p and pay.enabled(s) else []
        rows.append(Row(p.title if p else str(j.get("Role") or ""), p.company if p else str(j.get("Company") or ""),
                        _place(p, s) if p else "", p.url if p else str(j.get("URL") or ""), note,
                        ([f"tier {tier}"] if tier else []) + money,
                        action=_short(todo[0]) + (f" (+{len(todo) - 1} more)" if todo[1:] else "") if todo else ""))
    return Section("applied", "Applied for you", rows, "Submitted since the last email.", [x[2] for x in found])


def _deadline_section(s: Settings, c: dict[str, Any], jobs: dict[str, dict[str, Any]], items: list[dict[str, Any]], store: Store,
                      today: date) -> Section:
    found: list[tuple[tuple[bool, date], Row]] = []   # high-priority items sort first so the row cap never hides them
    for jid, j in jobs.items():
        p = store.load_posting(jid) if str(j.get("Status")) in _PRE_APPLY else None
        d = _day(p.closes_at) if p else None
        if p and d and 0 <= (d - today).days <= c["deadline_days"]:
            row = _job_row(p, s=s)
            row.when = _when(None, d, today).replace("due", "closes", 1)
            row.prompt = _prompt(c, "apply", title=p.title, company=p.company, job=jid)
            found.append(((True, d), row))
    for it in items:
        d = _day(it.get("Due"))
        if d and it.get("Type") != FOLLOW and ((d - today).days <= c["deadline_days"] or it.get("Priority") == "H"):
            # high priority (assessments, interviews): every digest until it is done, however far out
            why = str(it.get("Due reason") or "")
            found.append(((it.get("Priority") != "H", d), Row(_short(it.get("What to do") or ""), chips=[why] if why else [],
                                 icon="!", when=_when(_day(it.get("Created")), d, today),
                                 prompt=_prompt(c, "deadline", [str(it["ID"])] if it.get("ID") else [], str(it.get("Type") or "other"),
                                                what=_short(it.get("What to do") or "")))))
    sec = _cap(Section("deadlines", "Deadlines", [r for _, r in sorted(found, key=lambda x: x[0])]), c["section_max"])
    hs = sorted((it for it in items if it.get("Priority") == "H" and it.get("Type") != FOLLOW and _day(it.get("Due"))),
                key=lambda it: _day(it.get("Due")))
    sec.subject = (_due_line(hs[0], today) or "") if hs else ""
    return sec


_MOVED = ("screening", "interview", "offer")


def _moved_section(s: Settings, c: dict[str, Any], jobs: dict[str, dict[str, Any]], items: list[dict[str, Any]],
                   store: Store, today: date) -> Section:
    """Jobs whose status.json history entered screening/interview/offer in the last `moved_forward_days` and are
    still there (a later rejection drops them). From status history, so it works however the status changed."""
    found: list[tuple[str, str, date | None, Row]] = []
    for jid in jobs:
        try:
            st = json.loads((store.job_dir(jid) / "status.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(st, dict) or st.get("status") not in _MOVED:
            continue
        hit = next((h for h in reversed(st.get("history") or []) if isinstance(h, dict) and h.get("status") in _MOVED), None)
        when = _day(hit.get("at")) if hit else None
        p = store.load_posting(jid)
        if not when or not p or not 0 <= (today - when).days <= c["moved_forward_days"]:
            continue
        stage = "assessment" if hit["status"] == "screening" and "assess" in str(hit.get("note") or "").lower() else hit["status"]
        mine = sorted((i for i in items if str(i.get("JobID") or "") == jid and i.get("Type") != FOLLOW
                       and (_day(i.get("Created")) or when) >= when),  # older items belong to an earlier stage
                      key=lambda i: (_day(i.get("Due")) is None, _day(i.get("Due")) or today))
        due = _day(mine[0].get("Due")) if mine else None
        row = _job_row(p, stage, note=_short(mine[0].get("What to do") or "") if mine else "", s=s)
        row.when = _when(when, due, today)
        row.prompt = _prompt(c, "moved", [str(mine[0]["ID"])] if mine and mine[0].get("ID") else [],
                             stage=stage, company=p.company, title=p.title, job=jid)
        found.append((str(hit.get("at")), stage, due, row))
    found.sort(key=lambda x: x[0], reverse=True)
    companies = list(dict.fromkeys(r.company for *_, r in found))
    if len(companies) == 1:
        _, stage, due, r = found[0]
        subj = f"Next round: {r.company} {stage}" + (f" due {due:%b} {due.day}" if due else "")
    else:
        subj = f"Next round at {len(companies)} companies"
    return _cap(Section("moved", "You moved forward", [r for *_, r in found],
                        "A company moved you to the next round. Do these first." if found else "", subject=subj),
                c["section_max"])


def _sent_drafts(store: Store, jid: str) -> list[dict[str, Any]]:
    from careeros.follow_ups import _json

    return [x for x in _json(store.job_dir(jid) / "outreach.json").get("drafts") or []
            if isinstance(x, dict) and x.get("sent") is True and not x.get("replied")]


def _follow_rows(items: list[dict[str, Any]], jobs: dict[str, dict[str, Any]], store: Store, today: date,
                 s: Settings | None = None, c: dict[str, Any] | None = None) -> tuple[list[Row], set[str]]:
    """One row per job: the applied nudge and the outreach nudge of a job merge. Outreach rows first, then
    applied-only, longest wait first. Returns the rows and the job ids they cover."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for n, it in enumerate(i for i in items if i.get("Type") == FOLLOW and _kind(i) not in (REACH, REACH_FIRST)):
        groups.setdefault(str(it.get("JobID") or f"~{n}"), []).append(it)
    out: list[tuple[bool, int, Row]] = []
    for jid, its in groups.items():
        p = store.load_posting(jid) if not jid.startswith("~") else None
        drafts = _sent_drafts(store, jid) if p else []
        from careeros.follow_ups import second_after_days
        since_out = (_outreach_wait(store, jid, second_after_days(s))
                     if p and any(_kind(i) in (OUTREACH, OUTREACH14) for i in its) else None)
        since = since_out or _waiting_since(its[0], jobs, store)
        n = max(0, (today - since).days) if since else 0
        applied = _day((jobs.get(jid) or {}).get("DateApplied")) if p else None
        parts = [f"Applied {_d(applied)}"] if applied else []
        title = p.title if p else _short(its[0].get("What to do") or "")
        if since_out:
            names = list(dict.fromkeys(str(d["contact"]) for d in drafts if d.get("contact")))
            who = ", ".join(names[:2]) + (f" +{len(names) - 2}" if len(names) > 2 else "") or "a contact"
            verb = "emailed" if any(d.get("to") for d in drafts) else "messaged"
            parts.append(f"{verb} {who} {_d(since_out)}")
        parts.append(f"no reply ({_days(n)})" if since else "no reply yet")
        note = " \u00b7 ".join(parts)
        kinds = ("7d", "14d") if second_after_days(s) else ("7d",)
        nxt = next(((d, k) for d in drafts for k in kinds
                    if d.get(f"followup_{k}") and not d.get(f"followup_{k}_sent_at") and (k == "7d" or d.get("followup_7d_sent_at"))), None)
        ready = nxt is not None
        if nxt:
            action = ""   # drafted: the section note says how to send, once
        elif since_out:
            action = "No follow-up drafted yet; paste the prompt below into a Claude chat."
        else:
            action = "You have not emailed anyone yet; paste the prompt below to draft outreach."
        chips = ["follow-up ready"] if ready else []
        row = _job_row(p, *chips, note=note, s=s, action=action) if p else Row(title, note=note, chips=chips, icon="\u21bb", action=action)
        if not p and c is not None:   # orphan item (posting gone): Claude can still walk through it
            row.prompt = _prompt(c, "other", [str(i["ID"]) for i in its if i.get("ID")], FOLLOW,
                                 what=_short(its[0].get("What to do") or ""))
        elif p and c is not None:
            key = "send_followup" if nxt else "draft_followup" if since_out else "draft_outreach"
            row.prompt = _prompt(c, key, [str(i["ID"]) for i in its if i.get("ID")], title=p.title,
                                 company=p.company, job=jid, followup=nxt[1] if nxt else "")
        out.append((bool(since_out), n, row))
    out.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [r for _, _, r in out], {j for j in groups if not j.startswith("~")}


# Needs you: one row per Type, most urgent first. (singular/plural label, badge symbol)
_NEEDS = {"scam_suspected": ("scam warning", "scam warnings", "!"),
          "review": ("application ready for your review", "applications ready for your review", "\u2713"),
          "paste_text": ("posting needs its text pasted", "postings need their text pasted", "\u2022"),
          "qa_fail": ("QA failure to decide", "QA failures to decide", "\u00d7"),
          "injection_suspected": ("posting with hidden text to check", "postings with hidden text to check", "!"),
          "question": ("form question to answer", "form questions to answer", "?"),
          "ghost_job": ("possible ghost job", "possible ghost jobs", "~"),
          "captcha": ("CAPTCHA to solve", "CAPTCHAs to solve", "!"),
          "bot_detection": ("form blocked by bot checks", "forms blocked by bot checks", "!"),
          "laptop_required": ("step that needs your laptop", "steps that need your laptop", "\u2022"),
          "salary": ("salary question", "salary questions", "$"),
          "profile_gap": ("profile gap to fill", "profile gaps to fill", "?"),
          "referral": ("referral ask for you to send", "referral asks for you to send", "@"),
          "referral_ready": ("referral came through \u2192 submit", "referrals came through \u2192 submit", "\u2713"),
          "send_email": ("email to send", "emails to send", "@"),
          "send_linkedin": ("LinkedIn message to send", "LinkedIn messages to send", "@"),
          "other": ("other task", "other tasks", "\u2022")}


_ACT = {"scam_suspected": "Check each one, then skip the job or dismiss the warning.",
        "review": "Open each, read the résumé and letter, then submit. Or paste the prompt below into a Claude chat.",
        "paste_text": "Open each posting, copy its text, then run `careeros job describe <job_id>` (or paste it into a Claude chat). Until then it cannot be scored.",
        "qa_fail": "Decide per job: regenerate or skip. Or paste the prompt below into a Claude chat.",
        "injection_suspected": "Read the flagged text, then skip the job or clear the flag.",
        "question": "Paste the prompt below into a Claude chat; it drafts the answers for your approval.",
        "ghost_job": "Check if the posting is still live, then skip it or apply.",
        "captcha": "Open the form in your browser, solve the CAPTCHA, then paste the prompt below into a Claude chat.",
        "bot_detection": "Submit this one by hand in your browser, then mark it done in Today.",
        "laptop_required": "On your laptop, do the step named, then mark it done in Today.",
        "salary": "Give your answer once: paste the prompt below into a Claude chat so it is saved and reused.",
        "profile_gap": "Paste the prompt below into a Claude chat; it asks you only for the facts.",
        "referral": "Paste the prompt below into a Claude chat to draft the referral asks; you send them. Applications do not wait.",
        "referral_ready": "Submit it by hand (or confirm your referrer did), then paste the prompt below to mark it applied.",
        "send_email": "Paste the prompt below into a Claude chat; each email still needs your yes.",
        "send_linkedin": "Open the drafted message and send it yourself on LinkedIn (never automated).",
        "other": "Do each task, then mark it done in Today."}


# Types Claude can act on from chat; the rest (scam, ghost, LinkedIn, laptop steps...) are the candidate's alone.
_CHAT = {"review", "qa_fail", "question", "captcha", "salary", "profile_gap", "referral", "referral_ready", "send_email"}


def _needs_type(i: dict[str, Any]) -> str:
    """`review` Action Items that only ask for the posting text (alert imports, inbox-sync skill) are not applications."""
    ty = str(i.get("Type") or "other")
    return "paste_text" if ty == "review" and str(i.get("What to do") or "").lower().startswith("paste the posting text") else ty


def _needs_rows(items: list[dict[str, Any]], jobs: dict[str, dict[str, Any]], store: Store, url: str = "",
                today: date | None = None, c: dict[str, Any] | None = None) -> list[Row]:
    by: dict[str, list[dict[str, Any]]] = {}
    for i in items:
        if i.get("Type") != FOLLOW and _kind(i) != REACH_FIRST:
            by.setdefault(_needs_type(i), []).append(i)
    order = list(_NEEDS)
    rows = []
    def urgency(k: str) -> tuple[bool, int]:   # most urgent item of the group: overdue first, then H/M/L
        overdue = any(today and _day(i.get("Due")) and _day(i.get("Due")) < today for i in by[k])
        return (not overdue, min({"H": 0, "M": 1}.get(str(i.get("Priority") or ""), 2) for i in by[k]))

    for ty in sorted(by, key=lambda k: (*urgency(k), order.index(k) if k in order else len(order), -len(by[k]))):
        its, n = by[ty], len(by[ty])
        one, many, icon = _NEEDS.get(ty) or (f"{ty.replace('_', ' ')} item", f"{ty.replace('_', ' ')} items", "\u2022")
        ids = [str(i["ID"]) for i in its if i.get("ID")]
        pr = _prompt(c, ty if ty in PROMPTS else "other", ids, ty, what=_short(its[0].get("What to do") or "")) if c is not None and ty in _CHAT else ""
        if n == 1:
            rows.append(Row(_short(its[0].get("What to do") or one), icon=icon, action=_ACT.get(ty, _ACT["other"]), url=url, prompt=pr))
            continue
        title = f"{n} {many}"
        if ty in ("review", "paste_text"):
            names = []
            for i in its:
                jid = str(i.get("JobID") or "")
                p = store.load_posting(jid) if jid else None
                names.append(p.company if p else str((jobs.get(jid) or {}).get("Company") or ""))
            names = list(dict.fromkeys(x for x in names if x))
            if names:
                title += ": " + ", ".join(names[:3]) + (f" +{len(names) - 3}" if len(names) > 3 else "")
        rows.append(Row(title, icon=icon, action=_ACT.get(ty, _ACT["other"]), url=url, prompt=pr))
    return rows


def build_sections(s: Settings, today: date | None = None) -> list[Section]:
    """Non-empty sections in email order: moved forward, applied for you, follow up, deadlines, needs you, then the older ones. Every
    section shows at most `notify.section_max` rows; `count` is the full number, `more` what the cap hid."""
    today = today or date.today()
    c = config(s)
    cap = c["section_max"]
    tr, store = Tracker(settings=s), Store(s)
    jobs = {str(j["JobID"]): j for j in tr.list_jobs()}
    items = [i for i in tr.list_action_items(open_only=True) if i.get("Type") != "bottleneck"]  # developer digest's


    follow_rows, followed = _follow_rows(items, jobs, store, today, s, c)
    reach: list[tuple[int, Row]] = []
    for it in items:
        if _kind(it) != REACH or str(it.get("JobID") or "") in followed:
            continue
        p = store.load_posting(str(it.get("JobID") or "")) if it.get("JobID") else None
        since = _waiting_since(it, jobs, store)
        n = max(0, (today - since).days) if since else 0
        note = ("Applied today" if n == 0 else f"Applied {_days(n)} ago") + " \u00b7 no contact yet" if since else "no contact yet"
        row = _job_row(p, note=note) if p else Row(_short(it.get("What to do") or ""), note=note, icon="@")
        if not p:
            row.prompt = _prompt(c, "other", [str(it["ID"])] if it.get("ID") else [], FOLLOW,
                                 what=_short(it.get("What to do") or ""))
        else:
            row.prompt = _prompt(c, "draft_outreach", [str(it["ID"])] if it.get("ID") else [], title=p.title,
                                 company=p.company, job=p.job_id)
        reach.append((n, row))
    reach.sort(key=lambda x: -x[0])
    url = today_url(s)
    need_rows = _needs_rows(items, jobs, store, url, today, c)
    need_total = sum(1 for i in items if i.get("Type") != FOLLOW and _kind(i) != REACH_FIRST)
    reach_first = [Row(_short(i.get("What to do") or ""), icon="!",
                       prompt=_prompt(c, "reach_first", [str(i["ID"])] if i.get("ID") else [], FOLLOW,
                                      what=_short(i.get("What to do") or "")))
                   for i in items if _kind(i) == REACH_FIRST]
    needs = _cap(Section("needs", "Needs you", need_rows,
                         f"Tasks waiting on you. On your laptop, open Today at {url} (start it with `careeros ui`); "
                         "or do them by chat with Claude. Each line says how.", count=need_total), min(cap, 6))
    secs = [_moved_section(s, c, jobs, items, store, today),
            _applied_section(s, c, jobs, items, store, today),
            _cap(Section("follow", "Follow up", follow_rows, "Jobs you applied to or emailed with no reply yet. For each 'follow-up ready' one the follow-up is drafted: say \"send the follow-ups\" to Claude in chat."), cap),
            _deadline_section(s, c, jobs, items, store, today), needs,
            _cap(Section("reach_first", "Reach out before applying to more", reach_first, WHY[REACH_FIRST] if reach_first else ""), cap),
            _cap(Section("reach", "Reach out", [r for _, r in reach], WHY["reach_out"] if reach else ""), cap)]
    secs += _extra_sections(s, today, store)
    return [x for x in secs if x.rows]


def footer(c: dict[str, Any]) -> str:
    if c["every_days"]:
        return f"Sent every {c['every_days']} days by career-os. Change it in pipeline.yaml notify.every_days."
    if c["digest"] == "weekly":
        return f"Sent weekly on {c['weekly_day']} by career-os. Change it in pipeline.yaml notify.digest."
    return "Sent daily by career-os. Change it in pipeline.yaml notify.digest."


def _summary(secs: list[Section]) -> str:
    return (" \u00b7 ".join(f"{n} {w}" for n, w in counts(secs))
            or " \u00b7 ".join(f"{x.count if x.count >= 0 else len(x.rows)} {x.heading.lower()}" for x in secs) or "nothing urgent")


_START = ("moved", "deadlines", "follow", "needs", "reach_first", "reach", "watch")


def start_here(secs: list[Section], n: int = 3) -> list[Row]:
    """The few rows to do first: the top row of each section, most urgent section first, then second rows."""
    by = {x.key: x.rows for x in secs}
    out: list[Row] = []
    for depth in range(n):
        for k in _START:
            rows = by.get(k) or []
            if len(out) < n and depth < len(rows):
                out.append(rows[depth])
    return out


def _who(r: Row) -> str:
    return r.title + (f", {r.company}" if r.company else "")


def render_text(secs: list[Section], today: date | None = None, footer: str = "") -> str:
    def line(r: Row) -> str:
        first = f"- {r.title}" + (f", {r.company}" if r.company else "") + (f": {r.url}" if r.url and r.company else "")
        sub = " \u00b7 ".join([x for x in (r.location, r.note, r.when) if x] + [f"[{c}]" for c in r.chips])
        return (first + (f"\n  {sub}" if sub else "") + (f"\n  Next: {r.action}" if r.action else "")
                + (f"\n  Paste in Claude: {r.prompt}" if r.prompt else ""))

    out = ["Your job search today" + (f", {today.strftime('%a %d %b %Y')}" if today else "") + f"\n{_summary(secs)}"]
    top = start_here(secs)
    if top:
        out.append("Start here\n" + "\n".join(f"{i}. {_who(r)}" + (f"\n   {r.when}" if r.when else "")
                                               + (f"\n   Paste in Claude: {r.prompt}" if r.prompt else "")
                                               for i, r in enumerate(top, 1)))
    for x in secs:
        n = x.count if x.count >= 0 else len(x.rows)
        more = f"\n+{x.more} more: open Today (`careeros ui`)" if x.more else ""
        out.append(f"{x.heading} ({n})\n" + (f"  {x.note}\n" if x.note else "") + "\n".join(line(r) for r in x.rows) + more)
    if footer:
        out.append(footer)
    return "\n\n".join(out)


def build_digest(s: Settings, today: date | None = None) -> str | None:
    """Plain-text body, or None when every section is empty."""
    today = today or date.today()
    secs = build_sections(s, today)
    return render_text(secs, today, footer(config(s))) if secs else None


_LABEL = {"moved": ("next round", "next rounds"), "applied": ("job applied for you", "jobs applied for you"), "follow": ("follow-up due", "follow-ups due"),
          "deadlines": ("deadline soon", "deadlines soon"), "needs": ("task waiting on you", "tasks waiting on you")}


def counts(secs: list[Section]) -> list[tuple[int, str]]:
    """(n, label) per headline section, in email order: 6 jobs applied for you, 3 follow-ups, ..."""
    out = []
    for key in ("moved", "applied", "follow", "deadlines", "needs"):
        x = next((x for x in secs if x.key == key), None)
        n = (x.count if x.count >= 0 else len(x.rows)) if x else 0
        if n:
            one, many = _LABEL[key]
            out.append((n, one if n == 1 else many))
    return out


def _due_line(it: dict[str, Any], today: date) -> str | None:
    d = _day(it.get("Due"))
    what = re.sub(r"\s*[(:].*", "", str(it.get("What to do") or ""))   # "Globex assessments (one set…): …" -> name only
    return f"Due {_in_days((d - today).days)}: {_short(what, 35)}" if d else None


def deadline_urgents(s: Settings, today: date, hm: str | None = None, **kw: Any) -> list[str]:
    """ONE urgent email listing every pending next step (open high-priority Action Item with a due date, or on a job
    that moved to screening/interview/offer even with no due date). Sent at once when a step is new (`due:<ID>`), and
    again every morning at/after `notify.send_at` while any step is pending (`hm` = local "HH:MM"; user 2026-12-05).
    Called from the tick."""
    from careeros import mailstyle as ms

    tr, store = Tracker(settings=s), Store(s)
    moved = {str(j["JobID"]): str(j.get("Company") or "") for j in tr.list_jobs() if str(j.get("Status")) in _MOVED}
    steps = []
    for it in tr.list_action_items(open_only=True):
        d, jid = _day(it.get("Due")), str(it.get("JobID") or "")
        if it.get("Priority") != "H" or it.get("Type") == FOLLOW or not it.get("ID"):
            continue
        if d and d >= today:
            line = _due_line(it, today)
        elif not d and jid in moved:   # next round with no deadline given (e.g. an untimed assessment)
            line = f"Next step at {moved[jid] or it.get('Company') or 'a company'}: no deadline given"
        else:
            continue
        p = store.load_posting(jid) if jid else None
        steps.append((d or date.max, it, line, p))
    if not steps:
        return []
    sent = set(_state(s).get("urgent") or [])
    new = [st for st in steps if f"due:{st[1]['ID']}" not in sent]
    morning = hm is not None and hm >= config(s)["send_at"] and f"steps:{today.isoformat()}" not in sent
    if not new and not morning:
        return ["already_sent"]
    steps.sort(key=lambda x: x[0])
    if len(steps) == 1:
        subject = steps[0][2]
    else:
        names = [(p.company if p else str(it.get("Company") or _short(it.get("What to do") or "", 20)))
                 + (f" {d:%b} {d.day}" if d != date.max else "") for d, it, _l, p in steps]
        subject = f"{len(steps)} next steps: " + ", ".join(names)
        subject = subject if len(subject) <= 55 else subject[:54].rstrip(", ") + "\u2026"
    text, blocks = [], [ms.verdict(subject, "warn")]
    for i, (d, it, _l, p) in enumerate(steps, 1):
        role = f"{p.title} at {p.company}" if p else _short(it.get("What to do") or "", 60)
        when = _when(_day(it.get("Created")), None if d == date.max else d, today)
        what = re.split(r"(?<=[.!?])\s+", str(it.get("What to do") or "").strip())   # one sentence per line
        link = str(it.get("Link") or "")
        text += [f"{i}. {role}" + (f": {p.url}" if p and p.url else ""), f"   {when}", *(f"   {x}" for x in what)]
        text += ([f"   Invite: {link}"] if link else []) + [""]
        blocks.append(ms._row(
            f'<div style="border-top:1px solid #e2e8f0;padding-top:12px;font-size:16px;font-weight:700;line-height:1.4">'
            f'{i}. {_link(role, p.url if p else "")}</div>'
            f'<div style="padding-top:2px;font-size:13px;font-weight:700;color:#b45309">{_html.escape(when)}</div>'
            + "".join(f'<div class="m" style="padding-top:3px;font-size:14px;line-height:1.45;color:#334155">{_html.escape(x)}</div>'
                      for x in what)))
        if link:
            blocks.append(ms.button("Open the invite", link))
    html = ms.page("career-os", "Next steps", blocks, footer="Sent when a new next step appears and each morning until done; lists all pending ones. "
                   "Turn off: pipeline.yaml notify.urgent.")
    key = "due:" + ",".join(str(st[1]["ID"]) for st in new) if new else f"steps:{today.isoformat()}"
    res = send_urgent(s, key, subject, "\n".join(text).strip(), html=html, **kw)
    if res == "sent":   # a send after send_at also counts as today's morning email
        today_key = [f"steps:{today.isoformat()}"] if hm is not None and hm >= config(s)["send_at"] else []
        _save(s, urgent=sorted({*(_state(s).get("urgent") or []), *(f"due:{st[1]['ID']}" for st in new), *today_key}))
    return [res]


def subject_for(secs: list[Section]) -> str:
    own = next((x.subject for x in secs if x.subject and x.rows), None)   # moved forward, then a high-priority deadline
    if own:
        return f"{JOBS}: {own}"
    short = {"job applied for you": "applied", "jobs applied for you": "applied", "follow-up due": "follow-up",
             "follow-ups due": "follow-ups", "deadline soon": "due soon", "deadlines soon": "due soon",
             "task waiting on you": "task", "tasks waiting on you": "tasks"}
    order = {"applied": 0, "follow-up": 1, "follow-ups": 1, "due soon": 2}
    cs = sorted(((n, short.get(w, w)) for n, w in counts(secs)), key=lambda x: order.get(x[1], 3))[:2]
    if cs:   # short enough to read in an inbox list: "career-os · Jobs: 4 applied, 13 follow-ups"
        return f"{JOBS}: " + ", ".join(f"{n} {w}" for n, w in cs)
    return f"{JOBS}: what needs you today"


def initials(company: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", company)
    if not words:
        return "?"
    return (words[0][0] + words[1][0] if len(words) > 1 else words[0][:2]).upper()


def badge_colour(name: str) -> str:
    """Hex colour from the company name: stable, dark enough for white text (WCAG AA) at any hue."""
    hue = int(hashlib.sha1(name.lower().encode("utf-8")).hexdigest()[:6], 16) % 360 / 360
    r, g, b = colorsys.hls_to_rgb(hue, 0.30, 0.60)
    return f"#{round(r * 255):02x}{round(g * 255):02x}{round(b * 255):02x}"


def render_html(secs: list[Section], today: date | None = None, footer: str = "") -> str:
    """Email-safe, modelled on a job-alert mail: tables, inline CSS, no images/fonts/scripts, 600px column,
    dark-mode overrides in <style>."""
    e = _html.escape
    today = today or date.today()
    body = ""
    for x in secs:
        n = x.count if x.count >= 0 else len(x.rows)
        body += (f'<tr><td class="h" style="padding:28px 0 8px;font-size:13px;font-weight:700;letter-spacing:.04em;'
                 f'text-transform:uppercase;color:{"#15803d" if x.key == "moved" else "#475569"}">{e(x.heading)} ({n})</td></tr>')
        if x.note:
            body += f'<tr><td class="m" style="padding:0 0 8px;font-size:13px;line-height:1.4;color:#64748b">{e(x.note)}</td></tr>'
        for r in x.rows:
            t = e(r.title)
            if r.url.startswith(("https://", "http://")):
                t = f'<a href="{e(r.url, quote=True)}" class="a" style="color:#1d4ed8;text-decoration:none">{t}</a>'
            if r.company:
                badge = (f'<td width="40" height="40" align="center" valign="middle" style="width:40px;height:40px;'
                         f'border-radius:8px;background:{badge_colour(r.company)};color:#ffffff;font-size:15px;'
                         f'font-weight:700">{e(initials(r.company))}</td>')
                size = "16px"
            else:
                badge = (f'<td width="40" height="40" align="center" valign="middle" class="ib" style="width:40px;height:40px;'
                         f'border-radius:20px;background:#e2e8f0;color:#475569;font-size:16px;font-weight:700">{e(r.icon or chr(8226))}</td>')
                size = "15px"
            line2 = " &middot; ".join(e(v) for v in (r.company, r.location) if v)
            chips = "".join(f'<span class="c" style="display:inline-block;margin:4px 6px 0 0;padding:2px 8px;border-radius:10px;'
                            f'background:#e2e8f0;color:#475569;font-size:12px;line-height:1.4">{e(c)}</span>' for c in r.chips)
            text = "".join([
                f'<div class="t" style="font-size:{size};font-weight:700;line-height:1.35;color:#0f172a">{t}</div>',
                f'<div class="m" style="font-size:14px;line-height:1.4;color:#475569">{line2}</div>' if line2 else "",
                f'<div class="m" style="font-size:13px;line-height:1.4;color:#64748b">{e(r.note)}</div>' if r.note else "",
                f'<div style="font-size:13px;font-weight:700;line-height:1.4;color:#b45309">{e(r.when)}</div>' if r.when else "",
                f'<div class="t" style="padding-top:2px;font-size:13px;line-height:1.4;color:#0f172a"><b>Next:</b> {e(r.action)}</div>' if r.action else "",
                (f'<div class="m" style="padding-top:4px;font-size:12px;line-height:1.4;color:#475569">Paste in Claude:</div>'
                 f'<div class="p" style="margin-top:2px;padding:6px 8px;border-radius:6px;background:#f1f5f9;color:#0f172a;'
                 f'font-family:ui-monospace,Menlo,monospace;font-size:12px;line-height:1.4;user-select:all;-webkit-user-select:all">'
                 f'{e(r.prompt)}</div>') if r.prompt else "",
                f"<div>{chips}</div>" if chips else ""])
            body += (f'<tr><td class="row" style="padding:14px 0;border-top:1px solid #e2e8f0">'
                     f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
                     f'<td width="52" valign="top" style="width:52px"><table role="presentation" cellpadding="0" cellspacing="0">'
                     f'<tr>{badge}</tr></table></td><td valign="top">{text}</td></tr></table></td></tr>')
        if x.more:
            body += (f'<tr><td class="m" style="padding:6px 0 0;font-size:13px;color:#64748b">+{x.more} more: open Today '
                     f'(<code>careeros ui</code>)</td></tr>')
    foot = f'<tr><td class="m" style="padding:28px 0 0;font-size:12px;line-height:1.5;color:#64748b">{e(footer)}</td></tr>' if footer else ""
    top = "".join(
        f'<div style="padding-top:10px;font-size:15px;font-weight:700;line-height:1.35;color:#1e40af">{i}. {e(_who(r))}</div>'
        + (f'<div style="padding-top:2px;font-size:13px;font-weight:700;line-height:1.4;color:#b45309">{e(r.when)}</div>'
           if r.when else "")
        + (f'<div class="p" style="margin-top:4px;padding:6px 8px;border-radius:6px;background:#ffffff;color:#0f172a;'
           f'font-family:ui-monospace,Menlo,monospace;font-size:12px;line-height:1.4;user-select:all;-webkit-user-select:all">'
           f'{e(r.prompt)}</div>' if r.prompt else "") for i, r in enumerate(start_here(secs), 1))
    if top:
        top = ('<tr><td style="padding:16px 0 0"><div style="background:#eff6ff;border:1px solid #2563eb33;border-radius:8px;'
               'padding:14px 16px"><div style="font-size:12px;font-weight:700;letter-spacing:.05em;text-transform:uppercase;'
               f'color:#2563eb">Start here</div>{top}</div></td></tr>')
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light dark"><meta name="supported-color-schemes" content="light dark">'
        "<title>career-os digest</title><style>"
        "@media (prefers-color-scheme: dark){body,.bg{background:#0b1220 !important}.card{background:#111a2e !important}"
        ".row{border-color:#26334d !important}.h,.m{color:#94a3b8 !important}"
        ".a{color:#93c5fd !important}.t{color:#f8fafc !important}.c,.ib{background:#26334d !important;color:#cbd5e1 !important}}"
        "@media (max-width:620px){.card{padding:16px !important}}</style></head>"
        '<body class="bg" style="margin:0;padding:0;background:#f1f5f9;font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" class="bg" style="background:#f1f5f9"><tr>'
        '<td align="center" style="padding:16px 8px">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;width:100%"><tr>'
        '<td class="card" style="background:#ffffff;border-radius:10px;padding:24px">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0">'
        '<tr><td class="t" style="font-size:22px;font-weight:700;line-height:1.3;color:#0f172a">Your job search today</td></tr>'
        f'<tr><td class="m" style="padding-top:4px;font-size:13px;color:#64748b">{e(today.strftime("%a %d %b %Y"))}</td></tr>'
        f'<tr><td class="t" style="padding-top:8px;font-size:15px;line-height:1.4;color:#0f172a">{e(_summary(secs))}</td></tr>'
        f"{top}{body}{foot}</table></td></tr></table></td></tr></table></body></html>")


def _extra_sections(s: Settings, today: date, store: Store) -> list[Section]:
    """REQ-159 watch jobs not yet digested, REQ-160 heads-up before a high/peak season (once per window and year)."""
    rows = []

    def prio(jid: str) -> float:
        p, sc = store.load_posting(jid), store.load_score(jid)
        return pay.priority(s, p.model_dump(), sc.fit) if p and sc else 0

    pending = _state(s).get("watch_pending") or []
    for jid in sorted(pending, key=prio, reverse=True) if pay.enabled(s) else pending:
        p = store.load_posting(jid)
        sc = store.load_score(jid)
        if p:
            rows.append(_job_row(p, f"fit {sc.fit}" if sc else "", s=s))
            rows[-1].prompt = _prompt(config(s), "apply", title=p.title, company=p.company, job=jid)
    out = [_cap(Section("watch", "New at your target companies", rows), config(s)["section_max"])]
    up = _heads_up(s, today)
    if up:
        out.append(Section("season", "Coming up", [Row(f"{up['name']} starts {up['starts']} ({up['level']}). {up['advice']}", icon="i")]))
    return out


def _heads_up(s: Settings, today: date) -> dict[str, Any] | None:
    from careeros.runs.policy import upcoming_window

    try:
        up = upcoming_window(s.targets or {}, today)
    except Exception:  # noqa: BLE001 - a bad season config must not stop the digest
        return None
    return up if up and f"{up['name']}:{up['starts'][:4]}" not in (_state(s).get("season_pinged") or []) else None


def _state_path(s: Settings):
    return RunStore(s).dir / "notify.json"


def _state(s: Settings) -> dict[str, Any]:
    try:
        d = json.loads(_state_path(s).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(s: Settings, **upd: Any) -> None:
    p = _state_path(s)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({**_state(s), **upd}), encoding="utf-8")


_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def maybe_send_digest(s: Settings, now: datetime, *, sender: Callable[..., None] | None = None,
                      keychain: Callable[[str], str] | None = None) -> str:
    """`now` is naive local time. `notify.every_days: N` (send when the last digest is N+ days old) wins over `notify.digest`: daily (default) | weekly (on `weekly_day`) | off. Once per send
    day, first call at/after `send_at`. Returns a status word; any failure is `error: ...` and the next tick
    retries (nothing is recorded as sent)."""
    c = config(s)
    if not c["enabled"] or c["digest"] == "off":
        return "disabled"
    if not c["email"]:
        return "no_email"
    today = now.date()
    last = _day(_state(s).get("last_sent"))
    if last == today:
        return "already_sent"
    if c["every_days"]:
        if last and (today - last).days < c["every_days"]:
            return "not_today"
    elif c["digest"] == "weekly" and _DAYS[today.weekday()] != c["weekly_day"]:
        return "not_today"
    if now.strftime("%H:%M") < c["send_at"]:
        return "too_early"
    try:
        secs = build_sections(s, today)
        if not secs:
            return "empty"
        (sender or smtp_send)(c, subject_for(secs), render_text(secs, today, footer(c)), (keychain or keychain_password)(c["email"]),
                              html=render_html(secs, today, footer(c)))
        up = _heads_up(s, today)
        reported = sorted({*(_state(s).get("applied_reported") or []),
                           *next((x.ids for x in secs if x.key == "applied"), [])})
        _save(s, last_sent=today.isoformat(), watch_pending=[], applied_reported=reported,
              season_pinged=[*(_state(s).get("season_pinged") or []), *([f"{up['name']}:{up['starts'][:4]}"] if up else [])])
    except Exception as e:  # noqa: BLE001 - never crash the tick; the message never contains the password
        return f"error: {type(e).__name__}: {e}"[:200]
    return "sent"


_URGENT_FOOT = "Sent once by career-os the moment it found this. Turn off: pipeline.yaml notify.urgent."


def _link(text: str, url: str) -> str:
    e = _html.escape
    return (f'<a href="{e(url, quote=True)}" style="color:#1d4ed8;text-decoration:underline">{e(text)}</a>'
            if url.startswith(("https://", "http://")) else e(text))


def urgent_html(subject: str, body: str) -> str:
    """Urgent email look: the subject as the verdict; the first line (the role) linked to the first URL, once."""
    from careeros import mailstyle as ms

    lines = [x.strip() for x in body.splitlines() if x.strip()]
    links = [x for x in lines if x.startswith(("https://", "http://"))]
    rest = [x for x in lines if x not in links]
    first = (f'<div style="font-size:16px;font-weight:700;line-height:1.4">{_link(rest[0], links[0])}</div>'
             if rest and links else "")
    return ms.page("career-os", "Urgent", [ms.verdict(subject, "warn"),
                                           ms._row(first) if first else "", ms.section("", rest[1:] if first else rest),
                                           *(ms.button("Open link", u) for u in links[1:])], footer=_URGENT_FOOT)


def send_urgent(s: Settings, key: str, subject: str, body: str, *, sender: Callable[..., None] | None = None,
                keychain: Callable[[str], str] | None = None, html: str | None = None) -> str:
    """Email now (call it from a tick), not waiting for the digest. One send per `key`, forever. Subject gets
    "career-os · Jobs · Urgent: ". Status word like `maybe_send_digest`; failure leaves the key unsent so the next tick retries."""
    c = config(s)
    if not c["enabled"] or not c["urgent"]:
        return "disabled"
    if not c["email"]:
        return "no_email"
    sent_keys = _state(s).get("urgent") or []
    if key in sent_keys or (key.startswith("job:") and {f"watch:{key[4:]}", f"fresh:{key[4:]}"} & set(sent_keys)):
        return "already_sent"  # job:<id> is the shared key; old watch:/fresh: keys still count
    if key.startswith("job:"):
        from careeros.high_odds import DONE_STATUSES

        # status.json, not list_jobs(): skipped jobs move to the tracker's Skipped sheet
        if Store(s).get_status(key[4:]) in DONE_STATUSES:
            return "job_done"
    try:
        (sender or smtp_send)(c, f"{JOBS} \u00b7 Urgent: {subject}", body, (keychain or keychain_password)(c["email"]),
                              html=html or urgent_html(subject, body))
        _save(s, urgent=[*(_state(s).get("urgent") or []), key])
    except Exception as e:  # noqa: BLE001
        return f"error: {type(e).__name__}: {e}"[:200]
    return "sent"



URGENT_HEADERS = {"Importance": "high", "X-Priority": "1"}


def stall_email(s: Settings, title: str, body: str, *, sender: Callable[..., None] | None = None,
                keychain: Callable[[str], str] | None = None) -> str:
    """Urgent email to self that the scheduled pipeline stalled (runs/guard.py throttles it per cause). Subject
    "URGENT: career-os stalled: <title>", high-importance headers. Callers put only the cause and the one fix in it:
    no job titles, companies, counts or other personal data. Returns sent | disabled | no_email | error: ..."""
    c = config(s)
    if not c["enabled"]:
        return "disabled"
    if not c["email"]:
        return "no_email"
    try:
        (sender or smtp_send)(c, f"URGENT: career-os stalled: {title}", body, (keychain or keychain_password)(c["email"]),
                              headers=URGENT_HEADERS)
    except Exception as e:  # noqa: BLE001
        return f"error: {type(e).__name__}: {e}"[:200]
    return "sent"
