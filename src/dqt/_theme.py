"""The one stylesheet the report and the screens share (`VIZ-5`).

Private: this is how DQT paints its own pages.

Two reasons it exists. The first is duplication — `VIZ-2` and `VIZ-3` grew
near-identical CSS blocks in `reports.py` and `ui/pages.py`, and a severity
colour defined twice is a severity colour that will eventually mean two
different things.

The second is that **contrast has to be checkable**. `docs/PLAN-VIZ-UI.md` §4
commits DQT to WCAG 2.1 AA, and a commitment nothing measures is a wish. The
palette is named here and :data:`CONTRAST_REQUIREMENTS` says which pairs the
design puts in front of a reader and what each one owes them, so
``tests/unit/test_theme.py`` can compute every ratio and fail the build on a
colour that does not clear it.

Example:
    from dqt._theme import STYLESHEET

    page = document(title="t", body=body, css=STYLESHEET)
"""

from __future__ import annotations

__all__ = ["CONTRAST_REQUIREMENTS", "PALETTE", "STYLESHEET"]

#: Every colour DQT paints with, named once.
PALETTE: dict[str, str] = {
    "page": "#f4f6f9",
    "ink": "#1a1a2e",
    "muted": "#4a4a5e",
    "brand": "#0f3460",
    "on_brand": "#ffffff",
    "rule": "#e4e4e4",
    "stripe": "#f9f9f9",
    "track": "#e0e0e0",
    # Badge backgrounds and the text that sits on them.
    "ok_bg": "#d4edda",
    "ok_ink": "#155724",
    "warn_bg": "#fff3cd",
    "warn_ink": "#856404",
    "err_bg": "#f8d7da",
    "err_ink": "#721c24",
    # Severity marks. Darker than the conventional bootstrap-ish palette on
    # purpose: those are tuned to look right, and several of them do not
    # reach 3:1 against a near-white page, which is what WCAG 1.4.11 asks of
    # a graphical object. The word beside each mark carries the meaning
    # either way, but a mark nobody can see is not worth drawing.
    "sev_info": "#0e6c7d",
    "sev_warning": "#8a6100",
    "sev_error": "#c62828",
    "sev_critical": "#721c24",
}

#: The dark theme: the same variable names as :data:`PALETTE`, so one
#: stylesheet serves both and the contrast tests can measure each against
#: the same commitments. Chosen for the dark page, not inverted from the
#: light one -- a badge that is dark-on-light inverts to light-on-dark and
#: keeps its meaning, while the page, ink and brand are re-picked so text
#: clears 4.5:1 and marks 3:1 against a near-black background.
DARK_PALETTE: dict[str, str] = {
    "page": "#14161f",
    "ink": "#e8e9f0",
    "muted": "#a9adc2",
    "brand": "#6ea3e8",
    "on_brand": "#0b1220",
    "rule": "#2c2f3d",
    "stripe": "#1a1d29",
    "track": "#2c2f3d",
    "ok_bg": "#16321f",
    "ok_ink": "#7ce0a3",
    "warn_bg": "#332910",
    "warn_ink": "#f0d078",
    "err_bg": "#3a1a1f",
    "err_ink": "#f5a9b3",
    "sev_info": "#56cfe1",
    "sev_warning": "#e8b64c",
    "sev_error": "#f07575",
    "sev_critical": "#f2909a",
}

#: What the design owes a reader, as ``(foreground, background, minimum)``.
#:
#: 4.5:1 for body text and 3:1 for large text and graphical objects, per
#: WCAG 2.1 AA. Listing the pairs rather than deriving them is deliberate:
#: the question "which colours actually meet on screen" is answered by the
#: design, and a test that guessed would either miss a pair or invent one.
CONTRAST_REQUIREMENTS: tuple[tuple[str, str, float], ...] = (
    # Body text on the page.
    ("ink", "page", 4.5),
    ("muted", "page", 4.5),
    ("brand", "page", 4.5),
    ("ink", "stripe", 4.5),
    # Table headers.
    ("on_brand", "brand", 4.5),
    # Badges: text on its own background.
    ("ok_ink", "ok_bg", 4.5),
    ("warn_ink", "warn_bg", 4.5),
    ("err_ink", "err_bg", 4.5),
    # Graphical objects: bars against their track, marks against the page.
    ("brand", "track", 3.0),
    ("ink", "track", 4.5),
    ("sev_info", "page", 3.0),
    ("sev_warning", "page", 3.0),
    ("sev_error", "page", 3.0),
    ("sev_critical", "page", 3.0),
)

#: The same commitments, measured against :data:`DARK_PALETTE`. Dark mode
#: is not a second-class theme: a reader who chose it (or whose OS chose
#: it) owes the same AA ratios as one who did not.
DARK_CONTRAST_REQUIREMENTS: tuple[tuple[str, str, float], ...] = CONTRAST_REQUIREMENTS


def _variables(palette: dict[str, str]) -> str:
    """One CSS custom-property declaration per palette entry.

    Args:
        palette: A theme's colours, name -> six-digit hex.

    Returns:
        The variable lines, indented for the enclosing block. Underscores
        become hyphens (``on_brand`` -> ``--on-brand``): CSS variables are
        hyphenated by convention, palette names are Python identifiers.

    Example:
        assert "--page:" in _variables(PALETTE)
    """
    return "\n".join(f"    --{name.replace('_', '-')}: {value};" for name, value in palette.items())


def _stylesheet() -> str:
    """Build the shared stylesheet from both palettes.

    Returns:
        The CSS text. Every colour is a variable defined twice -- once for
        the light theme in ``:root``, once for the dark theme under
        ``[data-theme="dark"]`` -- and every rule paints through
        ``var(--…)``: one stylesheet, two themes, and the contrast tests
        measure what a reader actually sees in both. The print block keeps
        hard-coded light colours on purpose: a report prints on paper, and
        paper is white whatever the screen was.

    Example:
        assert "@media print" in _stylesheet()
    """
    colour = PALETTE
    return f""":root {{
{_variables(PALETTE)}
}}
[data-theme="dark"] {{
{_variables(DARK_PALETTE)}
}}
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{
    font-family: 'Segoe UI', Arial, sans-serif;
    background: var(--page); color: var(--ink); padding: 24px;
}}
h1 {{ font-size: 1.45rem; color: var(--brand); margin-bottom: 6px; }}
h2 {{ font-size: 1.02rem; color: var(--brand); margin: 28px 0 10px; }}
a {{ color: var(--brand); text-underline-offset: 2px; }}
a:focus-visible, [tabindex]:focus-visible {{
    outline: 3px solid var(--brand); outline-offset: 2px;
}}
nav {{ font-size: 0.83rem; margin-bottom: 14px; color: var(--muted); }}
nav a {{ color: var(--muted); text-decoration: none; }}
nav a:hover {{ color: var(--brand); text-decoration: underline; }}
nav span {{ color: var(--ink); font-weight: 600; }}
/* Tables are contained surfaces, not floating rules: one border, one
   radius, tabular numerals so columns line up down the page. */
table {{
    width: 100%; border-collapse: separate; border-spacing: 0;
    margin-bottom: 16px; font-size: 0.88rem;
    background: var(--stripe); border: 1px solid var(--rule);
    border-radius: 10px; overflow: hidden;
}}
th {{
    background: var(--brand); color: var(--on-brand);
    padding: 8px 12px; text-align: start;
}}
td {{
    padding: 7px 12px; border-bottom: 1px solid var(--rule);
    font-variant-numeric: tabular-nums;
}}
tr:last-child td {{ border-bottom: none; }}
tr:nth-child(even) td {{ background: var(--track); }}
code {{
    font-family: ui-monospace, "Cascadia Mono", Consolas, monospace;
    font-size: 0.86em; color: var(--ink); background: var(--track);
    border: 1px solid var(--rule); border-radius: 5px; padding: 1px 6px;
}}
.badge {{
    display: inline-block; padding: 2px 8px; border-radius: 12px;
    font-size: 0.78rem; font-weight: 600;
}}
.ok {{ background: var(--ok-bg); color: var(--ok-ink); }}
.warn {{ background: var(--warn-bg); color: var(--warn-ink); }}
.err {{ background: var(--err-bg); color: var(--err-ink); }}
.meta {{ font-size: 0.82rem; color: var(--muted); margin-bottom: 8px; }}
.empty {{ font-size: 0.9rem; color: var(--muted); padding: 8px 0; }}
/* The frame: one full-bleed bar carrying the wordmark and the controls --
   search, language, theme -- instead of three controls floating in a
   corner. "end" keeps the controls at the reading end under RTL. */
.lang-bar {{
    display: flex; align-items: center; gap: 10px;
    margin: -24px -24px 20px; padding: 10px 24px;
    background: var(--stripe); border-bottom: 1px solid var(--rule);
}}
.wordmark {{
    font-weight: 800; color: var(--brand); font-size: 1rem;
    letter-spacing: 0.02em;
}}
.lang-switch {{ font-size: 0.82rem; color: var(--muted); }}
.lang-switch:hover {{ color: var(--brand); }}
.search-form {{
    display: inline-flex; align-items: center; gap: 6px;
    margin-inline-start: auto;
}}
.frame-search {{
    padding: 5px 10px; border: 1px solid var(--rule); border-radius: 8px;
    font-size: 0.82rem; background: var(--page); color: var(--ink);
}}
.frame-search::placeholder {{ color: var(--muted); }}
.search-form button {{
    padding: 5px 10px; border: 1px solid var(--rule); border-radius: 8px;
    background: none; cursor: pointer; font-size: 0.82rem; color: inherit;
}}
.search-form button:hover, .theme-toggle:hover {{
    border-color: var(--brand); color: var(--brand);
}}
/* The theme toggle exists only when the bootstrap script ran: without JS
   there is nothing to flip the theme, and a button that does nothing is a
   lie. "html.js" is the bootstrap's own stamp. */
.theme-toggle {{ display: none; }}
html.js .theme-toggle {{
    display: inline-flex; align-items: center; background: none;
    cursor: pointer; border: 1px solid var(--rule); border-radius: 8px;
    padding: 4px 7px; color: inherit;
}}
.theme-toggle svg {{ display: block; }}
}}
/* Instant search: the input is server-rendered (its placeholder is
   translated) and hidden until JS can wire it; sorting needs no markup --
   the script enhances every header, and these rules make the headers look
   like what they are only when clicking them does something. */
.table-search {{ display: none; }}
html.js .table-search {{
    display: block; width: 100%; max-width: 420px; margin-bottom: 8px;
    padding: 6px 10px; border: 1px solid var(--rule); border-radius: 8px;
    background: var(--page); color: var(--ink); font: inherit;
}}
html.js th {{ cursor: pointer; }}
th[aria-sort="ascending"]::after {{ content: " \\25B2"; font-size: 0.7em; }}
th[aria-sort="descending"]::after {{ content: " \\25BC"; font-size: 0.7em; }}
/* Collapsible sections are native <details>: the fold is the browser's, so
   keyboard access, printing and scripting-off are free. The summary is the
   section heading, styled like one. */
details > summary {{
    cursor: pointer; font-weight: 600; color: var(--brand); margin: 16px 0 8px;
}}
details[open] > summary {{ margin-bottom: 8px; }}
/* Phones: the screens a DBA checks from a phone at 2am. Tables shrink
   rather than restructure -- a wide table scrolls the page, which a browser
   already does, and restructuring tables for small screens is how
   accessibility quietly dies. */
@media (max-width: 700px) {{
    body {{ padding: 10px; }}
    h1 {{ font-size: 1.2rem; }}
    table {{ font-size: 0.78rem; }}
    td, th {{ padding: 5px 6px; }}
    .lang-bar {{
        margin: -10px -10px 14px; padding: 8px 10px;
        flex-wrap: wrap; row-gap: 8px;
    }}
    .lang-switch {{ margin-inline-start: auto; }}
    .search-form {{ order: 2; width: 100%; margin-inline-start: 0; }}
}}
/* The wallboard: tiles per connection, coloured with the badge palette --
   one set of severity colours means one thing, in both delivery modes. */
.wall {{
    display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
    gap: 16px; margin-bottom: 16px;
}}
.tile {{ border-radius: 10px; padding: 18px; border: 1px solid var(--rule); }}
.wall-name {{
    font-size: 1.15rem; font-weight: 700; word-break: break-all; margin-bottom: 6px;
}}
.wall-status {{ margin-bottom: 6px; }}
.wall-stale {{ font-size: 0.85rem; font-weight: 600; margin-bottom: 6px; }}
.wall-age {{ font-size: 0.85rem; margin-bottom: 8px; }}
.wall-link {{ font-size: 0.82rem; }}
/* Charts from dqt.viz carry no colour of their own, so the page decides how
   one looks -- which is what lets a single set of primitives serve the report
   and the screens. */
.dqt-track {{ fill: var(--track); }}
.dqt-fill, .dqt-bar {{ fill: var(--brand); }}
.dqt-trend-line {{ stroke: var(--brand); stroke-width: 2; fill: none; }}
.dqt-trend-band {{ fill: var(--brand); opacity: 0.12; }}
.dqt-spark-line {{ stroke: var(--brand); stroke-width: 2; fill: none; }}
.dqt-scorecard, .dqt-score-bar {{ vertical-align: middle; }}
.dqt-unmeasured {{ display: none; }}
.dqt-bar-label, .dqt-bar-value {{ font-size: 11px; fill: var(--ink); }}
.dqt-figure {{
    margin: 0 0 12px 0; background: var(--stripe);
    border: 1px solid var(--rule); border-radius: 10px; padding: 14px;
}}
/* The text equivalent is shown, not hidden. A sighted reader gets the numbers
   without hovering, and nothing has to be maintained twice. It is a caption,
   not a headline: small, muted, quiet next to the chart it describes. */
.dqt-chart-text {{
    font-size: 0.74rem; color: var(--muted); margin-top: 8px; line-height: 1.45;
}}
/* Dimension cards: one uniform tile per dimension, chart and sparkline
   stacked inside, on a grid that fills the width evenly. */
.dqt-cards {{
    display: grid; grid-template-columns: repeat(auto-fill, minmax(215px, 1fr));
    gap: 12px; margin-bottom: 16px;
}}
.dqt-cards > * {{
    background: var(--stripe); border: 1px solid var(--rule);
    border-radius: 10px; padding: 12px;
}}
.dqt-cards > * .dqt-figure {{ background: none; border: none; padding: 0; margin: 0; }}
.dqt-cards > * .dqt-figure + .dqt-figure {{ margin-top: 10px; }}
.dqt-severity {{ vertical-align: middle; margin-inline-end: 4px; }}
.dqt-severity-info {{ fill: var(--sev-info); }}
.dqt-severity-warning {{ fill: var(--sev-warning); }}
.dqt-severity-error {{ fill: var(--sev-error); }}
.dqt-severity-critical {{ fill: var(--sev-critical); }}
/* The parts the browser draws by default still carry the design: text
   selection, the caret, and scrollbars. */
::selection {{ background: var(--brand); color: var(--on-brand); }}
input, select, textarea {{ caret-color: var(--brand); }}
* {{ scrollbar-width: thin; scrollbar-color: var(--rule) transparent; }}
::-webkit-scrollbar {{ width: 10px; height: 10px; }}
::-webkit-scrollbar-thumb {{ background: var(--rule); border-radius: 5px; }}
::-webkit-scrollbar-track {{ background: transparent; }}
@media print {{
    body {{ background: {colour["on_brand"]}; padding: 0; }}
    th {{
        background: {colour["on_brand"]}; color: {colour["ink"]};
        border-bottom: 2px solid {colour["ink"]};
    }}
}}
"""


#: The stylesheet both delivery modes use.
STYLESHEET = _stylesheet()
