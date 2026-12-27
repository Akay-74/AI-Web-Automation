"""Element mapper — assigns ``element_id`` to every interactive element.

The planner never writes a CSS selector. It picks an ``element_id`` off the
list this module produced from the real page, and the mapper resolves that id
back to a selector at execution time. A model cannot hallucinate an id that
is not on the page it was just shown.
"""

from typing import Optional

import structlog

from app.services.browser.state import InteractiveElement

logger = structlog.get_logger()

_MAX_ELEMENTS = 200

# One pass over the live DOM that returns everything the agent needs to look at
# a page: interactive elements, headings and visible text, and the two signals
# that make it hand over to a human (a visible CAPTCHA, a credential prompt).
# Doing it in one evaluate instead of four saves a CDP round trip each and
# forces layout once instead of several times.
#
# Elements are taken in document order. When a page has more candidates than
# the cap (a results page with hundreds of links), form fields are kept first,
# then whatever is in the viewport, then off-screen buttons, then off-screen
# links, so a search box below 500 links is never cut off.
_SNAPSHOT_JS = """(maxElements) => {
    const SELECTOR = [
        'a[href]', 'button', 'input', 'textarea', 'select',
        '[role="button"]', '[role="link"]', '[role="tab"]', '[role="menuitem"]',
        '[role="checkbox"]', '[role="radio"]', '[role="combobox"]',
        '[role="searchbox"]', '[role="textbox"]', '[role="option"]', '[role="switch"]',
        '[contenteditable="true"]', 'summary',
    ].join(',');
    const FIELD_ROLES = new Set(['combobox', 'searchbox', 'textbox', 'checkbox', 'radio', 'switch']);
    const vw = window.innerWidth, vh = window.innerHeight;

    const isVisible = (el, rect) => {
        if (rect.width === 0 || rect.height === 0) return false;
        const style = getComputedStyle(el);
        return !(style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0');
    };

    const selectorFor = (el) => {
        if (el.id) return '#' + CSS.escape(el.id);
        const testId = el.getAttribute('data-testid');
        if (testId) return `[data-testid="${CSS.escape(testId)}"]`;
        const name = el.getAttribute('name');
        if (name) {
            const sel = `${el.tagName.toLowerCase()}[name="${CSS.escape(name)}"]`;
            if (document.querySelectorAll(sel).length === 1) return sel;
        }
        const aria = el.getAttribute('aria-label');
        if (aria) {
            const sel = `[aria-label="${CSS.escape(aria)}"]`;
            if (document.querySelectorAll(sel).length === 1) return sel;
        }
        const path = [];
        let node = el;
        while (node && node !== document.body && node.nodeType === 1) {
            if (node.id) { path.unshift('#' + CSS.escape(node.id)); break; }
            let seg = node.tagName.toLowerCase();
            const parent = node.parentElement;
            if (parent) {
                const twins = Array.from(parent.children).filter(c => c.tagName === node.tagName);
                if (twins.length > 1) seg += `:nth-of-type(${twins.indexOf(node) + 1})`;
            }
            path.unshift(seg);
            node = parent;
        }
        return path.join(' > ');
    };

    const candidates = [];
    let order = 0;
    for (const el of document.querySelectorAll(SELECTOR)) {
        const rect = el.getBoundingClientRect();
        if (!isVisible(el, rect)) continue;
        const tag = el.tagName.toLowerCase();
        const role = el.getAttribute('role');
        const inView = rect.bottom > 0 && rect.top < vh && rect.right > 0 && rect.left < vw;
        let priority;
        if (['input', 'textarea', 'select'].includes(tag) || el.isContentEditable || FIELD_ROLES.has(role)) priority = 0;
        else if (inView) priority = 1;
        else if (tag === 'button' || tag === 'summary' || (role && role !== 'link')) priority = 2;
        else priority = 3;
        candidates.push({ el, rect, tag, role, priority, order: order++ });
    }

    let chosen = candidates;
    if (candidates.length > maxElements) {
        chosen = [...candidates].sort((a, b) => a.priority - b.priority || a.order - b.order)
            .slice(0, maxElements)
            .sort((a, b) => a.order - b.order);
    }

    const elements = chosen.map((c, id) => {
        const el = c.el;
        let name = el.getAttribute('aria-label') || el.getAttribute('title') || el.getAttribute('alt')
            || el.getAttribute('placeholder') || '';
        if (!name && el.labels && el.labels.length) name = (el.labels[0].innerText || '').trim();
        if (!name) name = (el.innerText || '').trim() || el.value || '';
        return {
            element_id: id,
            tag: c.tag,
            role: c.role || null,
            name: String(name).replace(/\\s+/g, ' ').slice(0, 100),
            type: el.getAttribute('type') || null,
            value: (el.value || '').slice(0, 100) || null,
            placeholder: el.getAttribute('placeholder') || null,
            href: (el.getAttribute('href') || '').slice(0, 200) || null,
            selector: selectorFor(el),
            enabled: !el.disabled,
            checked: (c.tag === 'input' && (el.type === 'checkbox' || el.type === 'radio')) ? !!el.checked : null,
        };
    });

    const headings = [];
    for (const h of document.querySelectorAll('h1, h2, h3')) {
        const text = (h.innerText || '').trim();
        if (!text) continue;
        headings.push({ level: h.tagName.toLowerCase(), text: text.slice(0, 150) });
        if (headings.length >= 15) break;
    }
    const bodyText = document.body ? (document.body.innerText || '') : '';
    const textPreview = bodyText.split('\\n').map(l => l.trim()).filter(Boolean).join('\\n').slice(0, 4000);

    const shown = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) return false;
        const st = getComputedStyle(el);
        return st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
    };
    let captcha = null;
    if (shown(document.querySelector('#challenge-running, #challenge-form'))) captcha = 'turnstile';
    else {
        const rc = document.querySelector('.g-recaptcha');
        if (shown(rc) && rc.getAttribute('data-size') !== 'invisible') captcha = 'recaptcha';
        else if (shown(document.querySelector('.h-captcha'))) captcha = 'hcaptcha';
    }
    let pause = null;
    for (const pw of document.querySelectorAll('input[type="password"]')) {
        if (shown(pw)) { pause = { type: 'login_page', reason: 'A password field is on screen' }; break; }
    }
    if (!pause) {
        for (const otp of document.querySelectorAll('input[autocomplete="one-time-code"]')) {
            if (shown(otp)) { pause = { type: 'two_factor', reason: 'A one-time code prompt is on screen' }; break; }
        }
    }

    return {
        title: document.title,
        elements,
        total_candidates: candidates.length,
        outline: {
            headings,
            text_preview: textPreview,
            links_count: document.querySelectorAll('a[href]').length,
            images_count: document.querySelectorAll('img').length,
        },
        captcha,
        pause,
    };
}"""


class ElementMapper:
    """Maps page elements to stable ids for the current page."""

    def __init__(self):
        self._elements: list[InteractiveElement] = []
        self._by_id: dict[int, InteractiveElement] = {}

    async def snapshot(self, page) -> Optional[dict]:
        """Read the whole page in one evaluate and remap the element ids.

        Returns the raw snapshot (elements, outline, title, captcha, pause), or
        None if the page could not be read, e.g. mid-navigation.
        """
        try:
            raw = await page.evaluate(_SNAPSHOT_JS, _MAX_ELEMENTS)
        except Exception as e:
            logger.warning("Page snapshot failed", error=str(e)[:200])
            self._elements, self._by_id = [], {}
            return None

        self._elements = [InteractiveElement(**el) for el in raw.get("elements", [])]
        self._by_id = {el.element_id: el for el in self._elements}
        logger.debug("Elements mapped", count=len(self._elements), candidates=raw.get("total_candidates"))
        return raw

    async def map_elements(self, page) -> list[InteractiveElement]:
        """Re-read the interactive elements of the current page."""
        await self.snapshot(page)
        return self._elements

    @property
    def elements(self) -> list[InteractiveElement]:
        return list(self._elements)

    def get(self, element_id: int) -> Optional[InteractiveElement]:
        """Return the mapped element, or None if that id is not on this page."""
        return self._by_id.get(element_id)

    def resolve(self, element_id: int) -> Optional[str]:
        """Return the CSS selector for an ``element_id``."""
        el = self._by_id.get(element_id)
        return el.selector if el else None
