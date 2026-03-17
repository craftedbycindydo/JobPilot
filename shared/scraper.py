"""Form field scrapers for job application pages.

Two scrapers:
  1. scrape_fields()       — standard DOM scraper (Greenhouse, Lever, Ashby)
  2. scrape_shadow_fields() — shadow DOM piercer (SmartRecruiters, etc.)
  3. detect_page_state()   — detect what kind of page you're on
  4. fill_field()          — React-safe field filling
"""

import json
import time
from typing import Any

from .cdp import CDPConnection


# ---------------------------------------------------------------------------
# JavaScript payloads
# ---------------------------------------------------------------------------

SCRAPE_JS = """
(() => {
    const fields = [];
    function getLabel(el) {
        if (el.getAttribute('aria-label')) return el.getAttribute('aria-label');
        const id = el.id;
        if (id) { const l = document.querySelector('label[for="'+id+'"]'); if (l) return l.innerText.trim(); }
        const pl = el.closest('label');
        if (pl) { const c = pl.cloneNode(true); c.querySelectorAll('input,select,textarea').forEach(i=>i.remove()); return c.innerText.trim(); }
        const p = el.closest('.field,.form-group,.form-field,[class*="field"],[class*="Field"]');
        if (p) { const l = p.querySelector('label,.label,[class*="label"],[class*="Label"],h3,h4,legend'); if (l&&l.innerText) return l.innerText.trim(); }
        return el.placeholder || el.name || '';
    }
    function isVisible(el) {
        const s = window.getComputedStyle(el);
        if (s.display==='none'||s.visibility==='hidden'||s.opacity==='0') return false;
        const r = el.getBoundingClientRect(); return r.width>0&&r.height>0;
    }
    function sel(el) {
        if (el.id) return '#'+CSS.escape(el.id);
        if (el.name) { const s=el.tagName.toLowerCase()+'[name="'+el.name+'"]'; if (document.querySelectorAll(s).length===1) return s; }
        return '';
    }

    document.querySelectorAll('input:not([type=hidden]),textarea,select').forEach(el => {
        if (!isVisible(el)) return;
        const t = el.type||el.tagName.toLowerCase();
        const f = {type:t, label:getLabel(el), name:el.name||'', id:el.id||'', value:el.value||'', selector:sel(el), required:el.required||el.getAttribute('aria-required')==='true'};
        if (t==='select'||el.tagName==='SELECT') f.options = Array.from(el.options||[]).map(o=>({v:o.value,t:o.text.trim(),s:o.selected})).filter(o=>o.v!=='');
        if (t==='file') f.accept = el.accept||'';
        if (t==='checkbox'||t==='radio') { f.checked=el.checked; f.groupName=el.name; }
        const rs = el.closest('[class*="select__"],[class*="Select__"]');
        if (rs) f.reactSelect = true;
        fields.push(f);
    });

    document.querySelectorAll('[class*="select__control"]').forEach(el => {
        if (!isVisible(el)) return;
        const fieldDiv = el.closest('.field,.form-group,[class*="field"],[class*="Field"]');
        const labelEl = fieldDiv?.querySelector('label');
        const ph = el.querySelector('[class*="placeholder"]');
        fields.push({type:'react-select', label: labelEl?.innerText?.trim()||'', placeholder: ph?.innerText?.trim()||''});
    });

    document.querySelectorAll('button[type=submit],input[type=submit],button:not([type])').forEach(el => {
        if (!isVisible(el)) return;
        const txt = (el.innerText||el.value||'').trim();
        if (txt.match(/submit|apply|send|next|continue/i)) fields.push({type:'submit',label:txt,selector:sel(el)});
    });

    const rc = document.querySelector('[data-sitekey],.g-recaptcha,#g-recaptcha');
    if (rc) fields.push({type:'recaptcha',siteKey:rc.getAttribute('data-sitekey')||'detect'});

    return JSON.stringify({
        url: location.href, title: document.title,
        hasForm: !!document.querySelector('form'),
        fieldCount: fields.length, fields: fields
    });
})()
"""

SHADOW_SCRAPE_JS = """
(() => {
    const fields = [];
    function walkShadow(root, depth) {
        if (depth > 10) return;
        const nodes = root.querySelectorAll('*');
        for (const el of nodes) {
            const tag = el.tagName.toLowerCase();
            if (['input', 'textarea', 'select'].includes(tag) && el.type !== 'hidden') {
                const r = el.getBoundingClientRect();
                if (r.width > 0 && r.height > 0) {
                    fields.push({
                        type: el.type || tag,
                        label: el.getAttribute('aria-label') || el.placeholder || el.name || '',
                        hostTag: root === document ? '' : (root.host?.tagName || ''),
                        id: el.id || '',
                        name: el.name || '',
                        required: el.required || false
                    });
                }
            }
            if (el.shadowRoot) walkShadow(el.shadowRoot, depth + 1);
        }
    }
    walkShadow(document, 0);

    // Find submit buttons in shadow DOM too
    function findSubmit(root) {
        root.querySelectorAll('button, [role="button"]').forEach(b => {
            const txt = (b.innerText||'').trim().toLowerCase();
            if (txt.includes('submit') || txt.includes('apply') || txt.includes('next')) {
                const r = b.getBoundingClientRect();
                if (r.width > 0) fields.push({type:'submit', label: b.innerText.trim(), hostTag: ''});
            }
            if (b.shadowRoot) findSubmit(b.shadowRoot);
        });
    }
    findSubmit(document);
    document.querySelectorAll('*').forEach(el => {
        if (el.shadowRoot) findSubmit(el.shadowRoot);
    });

    return JSON.stringify({
        url: location.href, title: document.title,
        fieldCount: fields.length, fields: fields,
        hasShadowDOM: true
    });
})()
"""

PAGE_STATE_JS = """
(() => {
    const applyBtns = Array.from(document.querySelectorAll('a, button, [role="button"]')).filter(el => {
        const txt = (el.innerText||'').toLowerCase();
        return (txt.includes('apply') || txt.includes('interested')) && el.getBoundingClientRect().width > 0;
    }).map(el => ({text: el.innerText.trim().substring(0,50), href: el.href||'', tag: el.tagName, target: el.target||''}));

    const iframes = Array.from(document.querySelectorAll('iframe')).map(f => ({
        src: f.src, w: f.getBoundingClientRect().width
    })).filter(f => f.src && f.w > 0 && !f.src.includes('recaptcha') && !f.src.includes('googleapis'));

    const hasShadowDOM = Array.from(document.querySelectorAll('*')).some(el => el.shadowRoot);

    // Detect ATS platform
    const url = location.href;
    let platform = 'unknown';
    if (url.includes('greenhouse.io') || url.includes('boards.greenhouse')) platform = 'greenhouse';
    else if (url.includes('lever.co')) platform = 'lever';
    else if (url.includes('ashbyhq.com')) platform = 'ashby';
    else if (url.includes('myworkdayjobs.com') || url.includes('workday.com')) platform = 'workday';
    else if (url.includes('smartrecruiters.com')) platform = 'smartrecruiters';
    else if (url.includes('linkedin.com')) platform = 'linkedin';
    else if (url.includes('indeed.com')) platform = 'indeed';
    else if (url.includes('icims.com')) platform = 'icims';
    else if (url.includes('jobvite.com')) platform = 'jobvite';

    return JSON.stringify({
        url: url, title: document.title, platform: platform,
        hasForm: !!document.querySelector('form'),
        visibleInputs: document.querySelectorAll('input:not([type=hidden])').length,
        applyButtons: applyBtns,
        iframes: iframes,
        hasShadowDOM: hasShadowDOM
    });
})()
"""

FILL_INPUT_JS_TEMPLATE = """
(() => {{
    const el = document.querySelector('{selector}');
    if (!el) return 'not found';
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    setter.call(el, '{value}');
    el.dispatchEvent(new Event('input', {{bubbles: true}}));
    el.dispatchEvent(new Event('change', {{bubbles: true}}));
    return 'filled';
}})()
"""

FILL_TEXTAREA_JS_TEMPLATE = """
(() => {{
    const el = document.querySelector('{selector}');
    if (!el) return 'not found';
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
    setter.call(el, `{value}`);
    el.dispatchEvent(new Event('input', {{bubbles: true}}));
    el.dispatchEvent(new Event('change', {{bubbles: true}}));
    return 'filled';
}})()
"""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def scrape_fields(cdp: CDPConnection) -> dict:
    """Scrape all visible form fields from the current page.

    Returns dict with keys: url, title, hasForm, fieldCount, fields.
    Works on Greenhouse, Lever, Ashby, and most standard HTML forms.
    """
    raw = cdp.evaluate(SCRAPE_JS)
    if not raw:
        return {"url": "", "title": "", "hasForm": False, "fieldCount": 0, "fields": []}
    return json.loads(raw)


def scrape_shadow_fields(cdp: CDPConnection) -> dict:
    """Scrape form fields inside Shadow DOM web components.

    Returns dict with keys: url, title, fieldCount, fields, hasShadowDOM.
    Required for SmartRecruiters and other sites using web components.
    """
    raw = cdp.evaluate(SHADOW_SCRAPE_JS)
    if not raw:
        return {"url": "", "title": "", "fieldCount": 0, "fields": [], "hasShadowDOM": False}
    return json.loads(raw)


def detect_page_state(cdp: CDPConnection) -> dict:
    """Detect what kind of page we're on and what strategy to use.

    Returns dict with keys: url, title, platform, hasForm, visibleInputs,
    applyButtons, iframes, hasShadowDOM.
    """
    raw = cdp.evaluate(PAGE_STATE_JS)
    if not raw:
        return {"url": "", "platform": "unknown", "hasForm": False,
                "visibleInputs": 0, "applyButtons": [], "iframes": [],
                "hasShadowDOM": False}
    return json.loads(raw)


def auto_scrape(cdp: CDPConnection) -> dict:
    """Automatically choose the right scraper based on page state.

    1. Try standard SCRAPE_JS first.
    2. If 0 fields and page has shadow DOM, try SHADOW_SCRAPE_JS.
    3. Returns whichever got more fields.
    """
    result = scrape_fields(cdp)
    if result["fieldCount"] > 0:
        return result

    # Check for shadow DOM
    state = detect_page_state(cdp)
    if state.get("hasShadowDOM"):
        shadow_result = scrape_shadow_fields(cdp)
        if shadow_result["fieldCount"] > 0:
            return shadow_result

    return result


def fill_input(cdp: CDPConnection, selector: str, value: str) -> str | None:
    """Fill a text input field using React-safe prototype setter injection."""
    safe_value = value.replace("'", "\\'").replace("\n", "\\n")
    safe_selector = selector.replace("'", "\\'")
    js = FILL_INPUT_JS_TEMPLATE.format(selector=safe_selector, value=safe_value)
    return cdp.evaluate(js)


def fill_textarea(cdp: CDPConnection, selector: str, value: str) -> str | None:
    """Fill a textarea field using React-safe prototype setter injection."""
    safe_value = value.replace("`", "\\`").replace("${", "\\${")
    safe_selector = selector.replace("'", "\\'")
    js = FILL_TEXTAREA_JS_TEMPLATE.format(selector=safe_selector, value=safe_value)
    return cdp.evaluate(js)


def click_apply_button(cdp: CDPConnection) -> str | None:
    """Find and click the Apply / I'm interested button on the page."""
    return cdp.evaluate("""
    (() => {
        const btns = Array.from(document.querySelectorAll('a, button, [role="button"]')).filter(el => {
            const txt = (el.innerText||'').toLowerCase();
            return (txt.includes('apply') || txt.includes('interested')) && el.getBoundingClientRect().width > 0;
        });
        if (btns.length > 0) { btns[0].click(); return 'clicked: ' + btns[0].innerText.trim(); }
        return 'not found';
    })()
    """)


def find_greenhouse_iframe(cdp: CDPConnection) -> str | None:
    """Check if page has a Greenhouse iframe and return its src URL."""
    return cdp.evaluate("""
    (() => {
        const iframes = document.querySelectorAll('iframe');
        for (const f of iframes) {
            if (f.src && f.src.includes('greenhouse')) return f.src;
        }
        return null;
    })()
    """)


def upload_file(cdp: CDPConnection, selector: str, file_path: str) -> dict:
    """Upload a file to an input[type=file] element via CDP DOM.setFileInputFiles."""
    cdp.send("DOM.getDocument")
    node = cdp.send("DOM.querySelector", {"nodeId": 1, "selector": selector})
    node_id = node.get("result", {}).get("nodeId")
    if not node_id:
        return {"error": f"Node not found for selector: {selector}"}
    return cdp.send("DOM.setFileInputFiles", {
        "files": [file_path],
        "nodeId": node_id,
    })
