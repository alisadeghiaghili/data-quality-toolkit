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
- ``SCREEN_SCRIPT`` runs at the end of the body and wires everything JS
  owns: the theme toggle, click-to-sort on every table, instant search on
  the marked blocks, and -- on pages whose body carries ``data-live`` -- a
  self-refresh that swaps in a re-fetched copy.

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

#: End-of-body wiring for the controls JS owns. Everything except the search
#: listeners is event delegation on the document, so it survives the live
#: swap untouched; the search inputs are re-rendered by the swap, so their
#: wiring lives in ``wireSearch`` and runs again after each swap (the
#: ``data-wired`` stamp keeps it idempotent). The storage writes are guarded
#: for the same privacy-mode reason as the bootstrap; a failed refresh keeps
#: the old content, because a screen that cannot update is still a screen
#: that works.
#: Timestamps follow the same pattern through ``relativizeTimes``: the
#: server renders the absolute instant, the script upgrades it to relative
#: words in the page's own language -- a small en/fa vocabulary lives here
#: because the upgrade is the script's, and the words it needs are the
#: script's. An unparseable or empty timestamp is left exactly as rendered.
SCREEN_SCRIPT = (
    "<script>\n"
    "(function(){"
    'document.addEventListener("click",function(ev){'
    'var b=ev.target.closest(".theme-toggle");'
    "if(!b)return;"
    "var d=document.documentElement,"
    'n=d.dataset.theme==="dark"?"light":"dark";'
    "d.dataset.theme=n;"
    'try{localStorage.setItem("dqt-theme",n)}catch(err){}'
    "});"
    'document.addEventListener("click",function(ev){'
    'var th=ev.target.closest("th");'
    'if(!th||!th.closest("table"))return;'
    'var tb=th.closest("table").tBodies[0];'
    "if(!tb)return;"
    "var hdr=th.parentNode,"
    "idx=Array.prototype.indexOf.call(hdr.children,th),"
    'asc=th.getAttribute("aria-sort")!=="ascending";'
    'Array.prototype.forEach.call(hdr.children,function(h){h.removeAttribute("aria-sort");});'
    'th.setAttribute("aria-sort",asc?"ascending":"descending");'
    "var rows=Array.prototype.slice.call(tb.rows);"
    "rows.sort(function(a,b){"
    'var av=a.cells[idx]?a.cells[idx].textContent:"",'
    'bv=b.cells[idx]?b.cells[idx].textContent:"",'
    'an=parseFloat(av.replace(",","")),'
    'bn=parseFloat(bv.replace(",",""));'
    "if(!isNaN(an)&&!isNaN(bn)&&an!==bn)return asc?an-bn:bn-an;"
    "if(!isNaN(an)&&isNaN(bn))return asc?-1:1;"
    "if(isNaN(an)&&!isNaN(bn))return asc?1:-1;"
    "return asc?av.localeCompare(bv):bv.localeCompare(av);"
    "});"
    "rows.forEach(function(r){tb.appendChild(r);});"
    "});"
    "function wireSearch(){"
    'Array.prototype.forEach.call(document.querySelectorAll(".table-search"),function(inp){'
    "if(inp.dataset.wired)return;"
    'inp.dataset.wired="1";'
    'var blk=inp.closest(".table-block"),'
    'tb=blk&&blk.querySelector("table")&&blk.querySelector("table").tBodies[0];'
    "if(!tb)return;"
    'inp.addEventListener("input",function(){'
    "var q=inp.value.trim().toLowerCase();"
    "Array.prototype.forEach.call(tb.rows,function(row){"
    "var hit=!q||row.textContent.toLowerCase().indexOf(q)!==-1;"
    'row.style.display=hit?"":"none";'
    "});"
    "});"
    "});"
    "}"
    "function relativizeTimes(){"
    'var w=(document.documentElement.lang==="fa")?'
    '{now:"همین حالا",min:"دقیقه پیش",hr:"ساعت پیش",day:"روز پیش"}'
    ':{now:"just now",min:"min ago",hr:"h ago",day:"d ago"};'
    "Array.prototype.forEach.call("
    'document.querySelectorAll("time.utc-time[datetime]"),function(t){'
    'var d=new Date(t.getAttribute("datetime"));'
    "if(isNaN(d.getTime()))return;"
    "var mins=Math.round((Date.now()-d.getTime())/60000),txt;"
    "if(mins<1)txt=w.now;"
    'else if(mins<60)txt=mins+" "+w.min;'
    'else if(mins<1440)txt=Math.round(mins/60)+" "+w.hr;'
    'else txt=Math.round(mins/1440)+" "+w.day;'
    "t.textContent=txt;"
    't.title=t.getAttribute("datetime")+" — "+d.toLocaleString();'
    "});}"
    "wireSearch();"
    "relativizeTimes();"
    'var live=document.body.getAttribute("data-live");'
    "if(live){"
    "setInterval(function(){"
    "fetch(location.href).then(function(r){return r.text()}).then(function(html){"
    'var doc=new DOMParser().parseFromString(html,"text/html"),'
    "y=window.scrollY;"
    "document.body.innerHTML=doc.body.innerHTML;"
    "document.title=doc.title;"
    "window.scrollTo(0,y);"
    "wireSearch();"
    "relativizeTimes();"
    "}).catch(function(){});"
    "},parseInt(live,10)*1000);"
    "}"
    "})();"
    "</script>"
)
