# Accessibility

Both CodeKiln user-facing web surfaces—the self-hosted team portal (`src/codekiln/portal.py`) and the static dashboard report (`src/codekiln/templates/report.html` / `samples/factory_report.html`)—are built to meet **WCAG 2.2 AA** across desktop and mobile (`320px`+) viewports.

## Built-In Accessibility Features

- **Document structure & landmarks:** Both views declare `<html lang="en">`, responsive `<meta name="viewport">`, a keyboard-reachable `<a class="skip-link" href="#main-content">Skip to main content</a>`, semantic `<header>`, `<main id="main-content" tabindex="-1">`, `<footer>`, and a single `<h1>` heading hierarchy.
- **Accessible forms & error handling (`portal.py`):** Every `<input>` has an explicit `<label for="...">` and `aria-describedby` hint; forms use `novalidate` with inline validation, `aria-invalid`, and an `aria-live="polite"` / `role="alert"` / `role="status"` banner that receives focus on errors instead of blocking `alert()` dialogs.
- **Keyboard & touch ergonomics:** Interactive buttons, links, inputs, and `<summary>` toggles enforce `min-height: 44px` (`min-width: 44px`), visible `3px solid` `:focus-visible` outlines, and horizontally scrollable tables carry `tabindex="0" role="region" aria-label="..."` plus `<caption>` and `<th scope="col">`.
- **Non-colour state indicators & contrast:** Matrix cells, checklists, solve badges, and job status badges pair colour with explicit numeric values or text labels (`pass`, `FAIL`, `QUEUED`, `DONE`, `killed`, `no result`) and AA-contrast foreground/background pairs.
- **Mobile reflow & reduced motion:** Responsive CSS stacks form controls cleanly below `40rem` with `overflow-x: clip` (preventing horizontal zoom/overflow) and honors `@media (prefers-reduced-motion: reduce)`.

## Verification

`tests/unit/test_accessibility.py` verifies landmarks, skip links, form labels, live regions, keyboard-scrollable table regions, `<caption>`/`scope` attributes, `:focus-visible`, `44px` tap targets, `prefers-reduced-motion`, and absence of inline event handlers across `portal.py`, `report_builder.py`, and `samples/factory_report.html`.
