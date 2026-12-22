"""Headless fill of a saved Ashby-like form (static HTML mirroring jobs.ashbyhq.com's markup)."""
from __future__ import annotations

from pathlib import Path

import pytest

from careeros.apply import gh_fill, submit
from careeros.apply.session import ApplySession

pytestmark = pytest.mark.integration

HTML = """<form>
<div data-field-path="_systemfield_name"><label>Legal Name</label><input id="_systemfield_name" type="text"></div>
<div data-field-path="_systemfield_email"><input id="_systemfield_email" type="email"></div>
<div data-field-path="r"><input type="file" id="_systemfield_resume"><script>
document.querySelector('#_systemfield_resume').onchange=e=>{const s=document.createElement('span');
s.textContent=e.target.files[0].name;e.target.parentNode.appendChild(s)}</script></div>
<div data-field-path="auth"><button type="button" aria-pressed="false" data-option="yes">Yes</button>
<button type="button" aria-pressed="false" data-option="no">No</button></div>
<div data-field-path="pref"><fieldset><input type="checkbox" id="c0"><label for="c0">Remote - US</label>
<input type="checkbox" id="c1"><label for="c1">NYC</label></fieldset></div>
<script>document.querySelectorAll('[data-option]').forEach(b=>b.onclick=()=>{
document.querySelectorAll('[data-option]').forEach(x=>x.setAttribute('aria-pressed',x===b))})</script></form>"""


def test_fill_ashby_form_reads_back(tmp_path):
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    page_file = tmp_path / "form.html"
    page_file.write_text(HTML)
    rows = [("_systemfield_name", "text", "Alex Example"), ("_systemfield_email", "text", "a@example.com"),
            ("r", "file", str(pdf)), ("auth", "boolean", "Yes"), ("pref", "checkbox_group", ["NYC"]),
            ("gone", "text", "not on the page")]
    plan = {"ats": "ashby", "apply_url": page_file.as_uri(), "fields": [
        {"field_id": i, "label": i, "type": t, "value": v, "source": "profile"} for i, t, v in rows]}
    with gh_fill.sync_playwright() as p:
        if not Path(p.chromium.executable_path).exists():  # local run without `playwright install chromium`; CI has it
            pytest.skip("Playwright chromium not installed")
        b = p.chromium.launch()
        try:
            summary = gh_fill.fill(plan, b.new_page(), tmp_path)
        finally:
            b.close()
    assert summary["filled"] == 5 and summary["failed"] == []
    assert summary["skipped"] == ["gone (not on this form)"]


BANNER = """<form onsubmit="document.body.append('Thank you for applying');return false"><button>Submit Application</button></form>
<div id="c" style="position:fixed;inset:0;background:#fff8"><button onclick="document.getElementById('c').remove()">Necessary Only</button></div>"""


def test_cookie_banner_over_submit_is_declined_then_clicked(tmp_path):
    with gh_fill.sync_playwright() as p:
        b = p.chromium.launch()
        try:
            page = b.new_page()
            page.set_content(BANNER)
            s = ApplySession.start("acme-1", "ashby")
            s.approve_submit("yes submit Acme")
            kind, _ = submit.click_once(s, tmp_path, page, wait_s=0)
        finally:
            b.close()
    assert kind == "confirmed"


# Location autocomplete like Ashby's: results arrive after a debounce, and picking one clears the box before the
# chosen place ("Springfield, Illinois, United States") is written back a moment later.
LOCATION = """<div data-field-path="_systemfield_location"><label>Location</label>
<input role="combobox" id="loc" autocomplete="off"><div role="listbox" id="lb"></div></div><script>
const box=document.getElementById('loc'), lb=document.getElementById('lb');
box.oninput=()=>setTimeout(()=>{lb.innerHTML='';
  [box.value+', Illinois, United States', box.value+' Township, Ohio, United States'].forEach(t=>{
    const o=document.createElement('div');o.setAttribute('role','option');o.textContent=t;
    o.onclick=()=>{box.value='';lb.innerHTML='';setTimeout(()=>{box.value=t},400)};lb.appendChild(o)})},200)
</script>"""


def test_location_read_back_waits_for_the_picked_place(tmp_path):
    from careeros.apply import ashby_fill
    with gh_fill.sync_playwright() as p:
        b = p.chromium.launch()
        try:
            page = b.new_page()
            page.set_content(LOCATION)
            ok = ashby_fill.fill_one(page, {"field_id": "_systemfield_location", "type": "location",
                                            "value": "Springfield, IL"})
            value = page.locator("#loc").input_value()
        finally:
            b.close()
    assert ok and value == "Springfield, Illinois, United States"


DATE = """<form><div data-field-path="_systemfield_email"><input type="email"></div>
<div data-field-path="d"><input placeholder="Pick date..."><script>
const i=document.querySelector('[data-field-path=d] input');i.onkeydown=e=>{if(e.key!=='Enter')return;
const t=new Date(i.value);i.value=isNaN(t)?'':[t.getMonth()+1,t.getDate()].map(n=>String(n).padStart(2,'0')).join('/')+'/'+t.getFullYear()}
</script></div></form>"""


@pytest.mark.parametrize("value, ok", [("2026-12-28", True), ("12/28/2026", True), ("2026", False)])
def test_date_read_back_checks_the_shown_date(tmp_path, value, ok):
    """Ashby's picker parses like `new Date(v)`: ISO is UTC midnight, so "2026-12-28" showed 12/27/2026 in New York
    and year-only "2026" showed 12/31/2025; read-back only checked non-empty (LESSONS 2026-12-10)."""
    page_file = tmp_path / "form.html"
    page_file.write_text(DATE)
    plan = {"ats": "ashby", "apply_url": page_file.as_uri(), "fields": [
        {"field_id": "d", "label": "Start date", "type": "date", "value": value, "source": "profile"}]}
    with gh_fill.sync_playwright() as p:
        if not Path(p.chromium.executable_path).exists():
            pytest.skip("Playwright chromium not installed")
        b = p.chromium.launch()
        try:
            page = b.new_context(timezone_id="America/New_York").new_page()
            summary = gh_fill.fill(plan, page, tmp_path)
            shown = page.locator("[data-field-path=d] input").input_value()
        finally:
            b.close()
    if ok:
        assert summary["filled"] == 1 and shown == "12/28/2026"
    else:
        assert summary["filled"] == 0 and summary["failed"]
