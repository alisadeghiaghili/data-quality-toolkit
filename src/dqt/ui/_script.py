"""The screens' progressive-enhancement scripts -- small, inline, no dependencies.

`docs/PLAN-VIZ-UI.md` §2.4: JavaScript is not required, not absent. Two
pieces ship with every screen:

- ``THEME_BOOTSTRAP`` runs in the head, before first paint, so a dark-mode
  reader never sees a white flash. It takes the theme from the URL
  (``?theme=``), then localStorage, then the OS preference -- in that order
  -- and stamps ``html.js``, the class that reveals the controls only JS
  can drive. With JS off there is no stamp, no toggle, and no flash: the
  page is already light and complete. If the bootstrap itself fails (a
  browser blocking storage), the same graceful path applies.
- ``SCREEN_SCRIPT`` runs at the end of the body and wires the controls JS
  owns -- today the theme toggle; sorting, search and live updates join it
  as they land.

Both are hand-written strings with no build step, shipped inside the page
the way the stylesheet is: the screens stay self-contained (email, archive,
ticket) and the repository keeps one language.
"""

from __future__ import annotations

__all__ = ["SCREEN_SCRIPT", "THEME_BOOTSTRAP"]

#: Pre-paint theme resolution + the ``js`` stamp. One line per concern,
#: wrapped in one try: a reader whose browser refuses storage gets the
#: light theme and no toggle, which is the same state JS-off readers get.
THEME_BOOTSTRAP = (
    "<script>\n"
    "try{"
    'var u=new URLSearchParams(location.search).get("theme"),'
    's=localStorage.getItem("dqt-theme");'
    "document.documentElement.dataset.theme="
    '(u==="dark"||u==="light")?u:(s==="dark"||s==="light")?s:'
    '(matchMedia("(prefers-color-scheme: dark)").matches?"dark":"light");'
    'document.documentElement.classList.add("js")'
    "}catch(e){}"
    "</script>"
)

#: End-of-body wiring for the controls JS owns. Event delegation keeps this
#: working for controls rendered after load; the storage write is guarded
#: for the same privacy-mode reason as the bootstrap.
SCREEN_SCRIPT = (
    "<script>\n"
    'document.addEventListener("click",function(ev){'
    'var b=ev.target.closest(".theme-toggle");'
    "if(!b)return;"
    "var d=document.documentElement,"
    'n=d.dataset.theme==="dark"?"light":"dark";'
    "d.dataset.theme=n;"
    'try{localStorage.setItem("dqt-theme",n)}catch(err){}'
    "});"
    "</script>"
)
