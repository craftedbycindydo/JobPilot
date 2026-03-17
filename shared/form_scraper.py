"""Universal form field scraper.

Scrapes ALL form fields from ALL frames on a page.
Returns structured data that AI can reason about.
"""

import asyncio
import json
import logging
from playwright.async_api import Page, Frame

logger = logging.getLogger(__name__)

# JavaScript that scrapes every form field on the page
SCRAPE_FIELDS_JS = """
() => {
    const fields = [];

    // Helper: get visible label for an element
    function getLabel(el) {
        // 1. aria-label
        if (el.getAttribute('aria-label')) return el.getAttribute('aria-label');

        // 2. Associated <label>
        const id = el.id;
        if (id) {
            const label = document.querySelector(`label[for="${id}"]`);
            if (label) return label.innerText.trim();
        }

        // 3. Parent label
        const parentLabel = el.closest('label');
        if (parentLabel) {
            const clone = parentLabel.cloneNode(true);
            // Remove the input itself from clone to get just label text
            const inputs = clone.querySelectorAll('input, select, textarea');
            inputs.forEach(i => i.remove());
            return clone.innerText.trim();
        }

        // 4. Preceding sibling or nearby label-like element
        const parent = el.closest('.field, .form-group, .form-field, [class*="field"], [class*="Field"]');
        if (parent) {
            const label = parent.querySelector('label, .label, [class*="label"], [class*="Label"], h3, h4, legend');
            if (label && label.innerText) return label.innerText.trim();
        }

        // 5. Placeholder
        if (el.placeholder) return el.placeholder;

        // 6. Name attribute (last resort)
        if (el.name) return el.name;

        return '';
    }

    // Helper: check if element is visible
    function isVisible(el) {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
        const rect = el.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0;
    }

    // Helper: get select options
    function getOptions(el) {
        return Array.from(el.options || []).map(o => ({
            value: o.value,
            text: o.text.trim(),
            selected: o.selected
        })).filter(o => o.value !== '');
    }

    // Helper: detect react-select
    function getReactSelectInfo(el) {
        const wrapper = el.closest('[class*="select__"], [class*="Select__"], [class*="css-"]');
        if (!wrapper) return null;

        const control = wrapper.querySelector('[class*="control"], [class*="Control"]');
        const placeholder = wrapper.querySelector('[class*="placeholder"], [class*="Placeholder"]');
        const singleValue = wrapper.querySelector('[class*="singleValue"], [class*="SingleValue"]');

        return {
            isReactSelect: true,
            currentValue: singleValue ? singleValue.innerText.trim() : '',
            placeholder: placeholder ? placeholder.innerText.trim() : '',
            wrapperSelector: getUniqueSelector(wrapper)
        };
    }

    // Helper: unique CSS selector for an element
    function getUniqueSelector(el) {
        if (el.id) return '#' + CSS.escape(el.id);
        if (el.name) {
            const tag = el.tagName.toLowerCase();
            const sel = `${tag}[name="${CSS.escape(el.name)}"]`;
            if (document.querySelectorAll(sel).length === 1) return sel;
        }
        // Build path
        const parts = [];
        let current = el;
        while (current && current !== document.body) {
            let selector = current.tagName.toLowerCase();
            if (current.id) {
                selector = '#' + CSS.escape(current.id);
                parts.unshift(selector);
                break;
            }
            const parent = current.parentElement;
            if (parent) {
                const siblings = Array.from(parent.children).filter(c => c.tagName === current.tagName);
                if (siblings.length > 1) {
                    const index = siblings.indexOf(current) + 1;
                    selector += `:nth-of-type(${index})`;
                }
            }
            parts.unshift(selector);
            current = current.parentElement;
        }
        return parts.join(' > ');
    }

    // Scrape text inputs
    document.querySelectorAll('input[type="text"], input[type="email"], input[type="tel"], input[type="url"], input[type="number"], input[type="search"], input:not([type])').forEach(el => {
        if (!isVisible(el)) return;
        const reactSelect = getReactSelectInfo(el);
        fields.push({
            type: reactSelect ? 'react-select' : 'text',
            inputType: el.type || 'text',
            label: getLabel(el),
            name: el.name || '',
            id: el.id || '',
            value: el.value || '',
            placeholder: el.placeholder || '',
            required: el.required || el.getAttribute('aria-required') === 'true',
            selector: getUniqueSelector(el),
            autocomplete: el.getAttribute('autocomplete') || '',
            pattern: el.getAttribute('pattern') || '',
            reactSelect: reactSelect,
            disabled: el.disabled
        });
    });

    // Scrape textareas
    document.querySelectorAll('textarea').forEach(el => {
        if (!isVisible(el)) return;
        fields.push({
            type: 'textarea',
            inputType: 'textarea',
            label: getLabel(el),
            name: el.name || '',
            id: el.id || '',
            value: el.value || '',
            placeholder: el.placeholder || '',
            required: el.required || el.getAttribute('aria-required') === 'true',
            selector: getUniqueSelector(el),
            disabled: el.disabled
        });
    });

    // Scrape select dropdowns
    document.querySelectorAll('select').forEach(el => {
        if (!isVisible(el)) return;
        fields.push({
            type: 'select',
            inputType: 'select',
            label: getLabel(el),
            name: el.name || '',
            id: el.id || '',
            value: el.value || '',
            required: el.required || el.getAttribute('aria-required') === 'true',
            selector: getUniqueSelector(el),
            options: getOptions(el),
            multiple: el.multiple,
            disabled: el.disabled
        });
    });

    // Scrape file inputs
    document.querySelectorAll('input[type="file"]').forEach(el => {
        if (!isVisible(el)) return;
        fields.push({
            type: 'file',
            inputType: 'file',
            label: getLabel(el),
            name: el.name || '',
            id: el.id || '',
            accept: el.accept || '',
            required: el.required,
            selector: getUniqueSelector(el),
            disabled: el.disabled
        });
    });

    // Scrape checkboxes
    document.querySelectorAll('input[type="checkbox"]').forEach(el => {
        if (!isVisible(el)) return;
        fields.push({
            type: 'checkbox',
            inputType: 'checkbox',
            label: getLabel(el),
            name: el.name || '',
            id: el.id || '',
            checked: el.checked,
            required: el.required,
            selector: getUniqueSelector(el),
            disabled: el.disabled
        });
    });

    // Scrape radio buttons
    document.querySelectorAll('input[type="radio"]').forEach(el => {
        if (!isVisible(el)) return;
        fields.push({
            type: 'radio',
            inputType: 'radio',
            label: getLabel(el),
            name: el.name || '',
            id: el.id || '',
            value: el.value || '',
            checked: el.checked,
            required: el.required,
            selector: getUniqueSelector(el),
            groupName: el.name,
            disabled: el.disabled
        });
    });

    // Detect submit buttons
    document.querySelectorAll('button[type="submit"], input[type="submit"], button:not([type])').forEach(el => {
        if (!isVisible(el)) return;
        const text = el.innerText || el.value || '';
        if (text.match(/submit|apply|send|next|continue/i)) {
            fields.push({
                type: 'submit',
                inputType: 'submit',
                label: text.trim(),
                selector: getUniqueSelector(el),
                disabled: el.disabled
            });
        }
    });

    // Detect reCAPTCHA
    const recaptcha = document.querySelector('[class*="recaptcha"], #g-recaptcha, [data-sitekey]');
    if (recaptcha) {
        const siteKey = recaptcha.getAttribute('data-sitekey') || '';
        fields.push({
            type: 'recaptcha',
            inputType: 'recaptcha',
            label: 'reCAPTCHA',
            siteKey: siteKey,
            selector: getUniqueSelector(recaptcha)
        });
    }

    return fields;
}
"""

# JavaScript to detect page context
PAGE_CONTEXT_JS = """
() => {
    const url = window.location.href;
    const title = document.title;
    const h1 = document.querySelector('h1')?.innerText || '';
    const h2 = document.querySelector('h2')?.innerText || '';

    // Detect ATS platform
    let platform = 'unknown';
    if (url.includes('greenhouse.io') || url.includes('boards.greenhouse')) platform = 'greenhouse';
    else if (url.includes('lever.co') || url.includes('jobs.lever')) platform = 'lever';
    else if (url.includes('ashbyhq.com')) platform = 'ashby';
    else if (url.includes('myworkdayjobs.com') || url.includes('workday.com')) platform = 'workday';
    else if (url.includes('linkedin.com')) platform = 'linkedin';
    else if (url.includes('indeed.com')) platform = 'indeed';
    else if (url.includes('smartrecruiters.com')) platform = 'smartrecruiters';
    else if (url.includes('icims.com')) platform = 'icims';
    else if (url.includes('jobvite.com')) platform = 'jobvite';
    else if (url.includes('bamboohr.com')) platform = 'bamboohr';
    else if (url.includes('breezy.hr')) platform = 'breezy';
    else if (url.includes('recruitee.com')) platform = 'recruitee';
    else if (url.includes('jazz.co') || url.includes('applytojob.com')) platform = 'jazzhr';

    // Detect if this is an application form
    const hasForm = !!document.querySelector('form');
    const hasFileInput = !!document.querySelector('input[type="file"]');
    const hasSubmit = !!document.querySelector('button[type="submit"], input[type="submit"]');
    const bodyText = document.body.innerText.substring(0, 3000).toLowerCase();
    const isApplicationForm = hasForm && (
        bodyText.includes('apply') ||
        bodyText.includes('application') ||
        bodyText.includes('resume') ||
        bodyText.includes('cover letter') ||
        hasFileInput
    );

    // Detect multi-step form
    const hasSteps = !!document.querySelector(
        '[class*="step"], [class*="Step"], [class*="progress"], [class*="wizard"], [role="progressbar"]'
    );
    const hasNext = !!document.querySelector(
        'button:not([type="submit"])'
    );

    return {
        url, title, h1, h2, platform,
        isApplicationForm, hasForm, hasFileInput, hasSubmit,
        hasSteps, hasNext,
        formCount: document.querySelectorAll('form').length,
        frameCount: window.frames.length
    };
}
"""


async def scrape_page(page: Page) -> dict:
    """Scrape all form fields from all frames on the page.

    Returns:
        {
            "context": { url, title, platform, isApplicationForm, ... },
            "fields": [ { type, label, name, selector, ... }, ... ],
            "frames_scraped": int
        }
    """
    # Get page context
    context = await page.evaluate(PAGE_CONTEXT_JS)

    # Scrape main frame
    all_fields = await page.evaluate(SCRAPE_FIELDS_JS)
    frames_scraped = 1

    # Scrape all sub-frames
    for frame in page.frames:
        if frame == page.main_frame:
            continue
        url = frame.url
        if not url or "about:blank" in url or "recaptcha" in url or "google.com" in url:
            continue
        try:
            frame_fields = await frame.evaluate(SCRAPE_FIELDS_JS)
            for f in frame_fields:
                f["frame"] = url
            all_fields.extend(frame_fields)
            frames_scraped += 1
        except Exception as e:
            logger.debug("Failed to scrape frame %s: %s", url, e)

    # Deduplicate by selector
    seen = set()
    unique_fields = []
    for f in all_fields:
        key = f.get("selector", "") + f.get("frame", "")
        if key not in seen:
            seen.add(key)
            unique_fields.append(f)

    return {
        "context": context,
        "fields": unique_fields,
        "frames_scraped": frames_scraped,
    }


def fields_summary(scraped: dict) -> str:
    """Human-readable summary of scraped fields for AI prompt."""
    ctx = scraped["context"]
    lines = [
        f"Page: {ctx['title']} ({ctx['url']})",
        f"Platform: {ctx['platform']}",
        f"Application form: {ctx['isApplicationForm']}",
        f"Multi-step: {ctx['hasSteps']}",
        f"Fields found: {len(scraped['fields'])}",
        f"Frames scraped: {scraped['frames_scraped']}",
        "",
    ]

    for i, f in enumerate(scraped["fields"]):
        ftype = f["type"]
        label = f.get("label", "")
        required = " [REQUIRED]" if f.get("required") else ""
        current = f.get("value", "") or f.get("checked", "")
        extra = ""

        if ftype == "select":
            opts = f.get("options", [])
            opt_texts = [o["text"] for o in opts[:10]]
            extra = f" options=[{', '.join(opt_texts)}{'...' if len(opts) > 10 else ''}]"
        elif ftype == "react-select":
            rs = f.get("reactSelect", {})
            extra = f" (react-select, placeholder='{rs.get('placeholder', '')}')"
        elif ftype == "file":
            extra = f" accept={f.get('accept', '*')}"
        elif ftype == "radio":
            extra = f" group={f.get('groupName', '')} value={f.get('value', '')}"
        elif ftype == "recaptcha":
            extra = f" siteKey={f.get('siteKey', 'detect-at-runtime')}"

        filled = f" filled='{current}'" if current else ""
        lines.append(f"  [{i}] {ftype}: \"{label}\"{required}{filled}{extra}")

    return "\n".join(lines)
