"""Agreement interstitials: a page between the posting and the form that only asks the candidate to agree
(JobScore `application_agreements`: AI-in-interviews policy + "I attest ... truthful", BACK / AGREE).

The decision is made here, in code, never left to the skill: the agree click is passed only when the runner already
allowed auto-submit for this job (`CAREEROS_AUTO_SUBMIT=1`, from `runs.auto_submit`: tier, safety, dream list).
Otherwise the session stops with a reason. Submitting stays behind every later gate (QA, résumé fidelity, safety).
"""
from __future__ import annotations

import re

# Labels that only acknowledge. A page with any submit-like control is a form, never an interstitial.
AGREE = re.compile(r"^\s*(i\s+)?(agree|accept|acknowledge|understand|consent)\b|^\s*(continue|proceed|next)\s*$", re.I)
SUBMIT = re.compile(r"\b(submit|send|apply|finish)\b", re.I)
POLICY = re.compile(r"\b(attest|agree|acknowledg|consent|truthful|policy|terms|certify|misrepresentation)", re.I)


def agreement_action(text: str, buttons: list[str], auto_submit: bool) -> tuple[str, str] | None:
    """None: not an agreement interstitial. ("click", <label>) when auto-submit is allowed, else
    ("stop", <reason for the Action Item>)."""
    if any(SUBMIT.search(b) for b in buttons) or not POLICY.search(text or ""):
        return None
    label = next((b.strip() for b in buttons if AGREE.search(b)), None)
    if label is None:
        return None
    if auto_submit:
        return "click", label
    return "stop", f"agreement page (attestation/policy) before the form: click {label} yourself, then fill"
