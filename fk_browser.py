# v7
"""Selenium layer. Every step is defensive: it retries, falls back, and never hangs the run."""
import logging
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from fk_parsing import build_review_url, classify_page, parse_keyword_percentages, parse_reviews_detailed

log = logging.getLogger("fk")


# --------------------------------------------------------------------------- #
# Driver + small utilities
# --------------------------------------------------------------------------- #
def make_driver(headless=False, profile_dir=None, block_images=False):
    opts = webdriver.ChromeOptions()
    if headless:
        opts.add_argument("--headless=new")
    if profile_dir:
        profile_path = Path(profile_dir)
        if not profile_path.is_absolute():
            profile_path = Path(__file__).resolve().parent / profile_path
        profile_path.mkdir(parents=True, exist_ok=True)
        opts.add_argument(f"--user-data-dir={profile_path}")
    opts.add_argument("--window-size=1400,1000")
    opts.add_argument("--disable-notifications")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_argument("--lang=en-IN")
    if block_images:                       # reviews are text: skipping images/fonts makes every load faster
        opts.add_experimental_option("prefs", {"profile.managed_default_content_settings.images": 2})
    # Selenium >= 4.6 downloads the matching chromedriver automatically (Selenium Manager).
    drv = webdriver.Chrome(options=opts)
    drv.set_page_load_timeout(60)
    drv.set_script_timeout(30)          # a stuck JS call must fail in 30 s, not hang the whole run
    try:                                 # ...and so must any single driver command (default is 120 s+)
        drv.command_executor.set_timeout(90)
    except Exception:
        pass
    return drv


def page_text(driver):
    try:
        return driver.execute_script("return document.body ? document.body.innerText : ''") or ""
    except WebDriverException:
        return ""


def wait_for_content(driver, timeout=25, min_chars=200):
    try:
        WebDriverWait(driver, timeout).until(lambda d: len(page_text(d)) > min_chars)
        return True
    except Exception:
        return False


def js_click(driver, el):
    try:
        el.click()
    except Exception:
        driver.execute_script("arguments[0].click();", el)


def dump_diagnostics(driver, diag_dir, tag):
    """Save HTML + screenshot so a broken selector can be fixed in minutes."""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", tag)[:40]
    base = diag_dir / f"{safe}_{stamp}"
    try:
        (base.with_suffix(".html")).write_text(driver.page_source, encoding="utf-8")
        driver.save_screenshot(str(base.with_suffix(".png")))
        log.info("Diagnostics saved: %s.[html|png]", base.name)
        return str(base)
    except Exception as exc:
        log.warning("Could not save diagnostics: %s", exc)
        return None


def safe_get(driver, url, retries=2, wait=25):
    last = None
    for attempt in range(1, retries + 2):
        try:
            driver.get(url)
            if wait_for_content(driver, wait):
                return True
        except WebDriverException as exc:
            last = exc
        log.warning("Load attempt %d failed for %s", attempt, url[:80])
        time.sleep(2 * attempt)
    if last:
        log.warning("Last load error: %s", str(last)[:150])
    return False


def _visible(driver, xpath):
    return [e for e in driver.find_elements(By.XPATH, xpath) if e.is_displayed()]


# Login lives in fk_login.py (login_to_flipkart).


# --------------------------------------------------------------------------- #
# Live page adapter. fk_collect.py talks to this interface only, so the whole
# pipeline can be tested offline with a fake page.
# --------------------------------------------------------------------------- #
_DATE_COUNT_JS = ("return (document.body.innerText.match(/\\d+\\s+(?:day|week|month|year)s?\\s+ago/gi)||[]).length")

# Click ONLY the 'more' control that follows a text span ending in an ellipsis
# (never the capital-M "More" menu in the site header).
_EXPAND_JS = """
let n=0;
document.querySelectorAll('span,div').forEach(e=>{
  if(e.children.length!==0) return;
  if((e.textContent||'').trim()!=='more') return;
  const p=e.previousElementSibling;
  if(p && /(\\.\\.\\.|\\u2026)\\s*$/.test(p.textContent||'')){ try{e.click(); n++;}catch(_){} }
});
return n;"""

# Flipkart loads more reviews when the 'Hang on, loading content' sentinel scrolls into view.

_SCROLL_JS = """
const s=[...document.querySelectorAll('div')].find(e=>e.children.length===0&&/loading content/i.test(e.textContent||''));
if(s) s.scrollIntoView({block:'end'});
window.scrollTo(0, document.body.scrollHeight);
return !!s;"""
_NUDGE_UP_JS = "window.scrollBy(0, -Math.round(window.innerHeight * 1.5)); return true;"

_TOPICS_JS = """
const norm=t=>(t||'').replace(/\\s+/g,' ').trim();
const anchors=[...document.querySelectorAll('button,[role=button],a,div,span')]
  .filter(e=>e.children.length===0&&norm(e.textContent)==='Overall');
for(const a of anchors){
  let node=a;
  for(let i=0;i<4&&node&&node.parentElement;i++){
    node=node.parentElement;
    const labels=[...node.children].map(c=>norm(c.innerText||c.textContent)).filter(t=>t&&t.length<=30);
    if(labels.length>=3&&labels.includes('Overall')) return labels;
  }
}
return [];"""

# Click a chip by its exact label, but only the one that sits in the chip ROW (a container whose children
# include several of the sibling labels). This avoids matching the same words elsewhere on the page,
# e.g. 'Latest' / 'Positive' in review text or 'Sound Quality' in a keyword chip.
# Third argument `strict`: when true there is NO fallback to "any element with that text" - if the chip row
# does not contain the label the function returns false (the caller can then wait and look again).
_CLICK_CHIP_JS = """
const norm=t=>(t||'').replace(/\\s+/g,' ').trim();
const label=arguments[0], group=arguments[1]||[], strict=!!arguments[2];
const need=Math.min(3, group.length);
const shown=e=>!!(e.offsetWidth||e.offsetHeight||e.getClientRects().length);
const cands=[...document.querySelectorAll('button,[role=button],a,div,span')]
  .filter(e=>e.children.length===0&&norm(e.textContent)===label&&shown(e));
let target=null;
for(const c of cands){
  let node=c;
  for(let i=0;i<5&&node&&node.parentElement&&!target;i++){
    node=node.parentElement;
    const texts=[...node.children].map(k=>norm(k.innerText||k.textContent));
    if(texts.includes(label)&&group.filter(g=>texts.includes(g)).length>=need) target=c;
  }
  if(target) break;
}
if(!target&&!strict&&cands.length) target=cands[0];
if(!target) return false;
target.scrollIntoView({block:'center'});
target.click();
return true;"""

_SORT_LABELS = {
    "MOST_RECENT": "Latest",
    "MOST_HELPFUL": "Most Helpful",
    "POSITIVE_FIRST": "Positive",
    "NEGATIVE_FIRST": "Negative",
}
_SORT_GROUP = ["Most Helpful", "Latest", "Positive", "Negative"]


# --------------------------------------------------------------------------- #
# Review cards -> 'Complete Review' side panel.
#
# Topic lists (Sound Quality, Bass, ...) show only an excerpt, a shortened name and the date: NO stars and
# not the headline.  Those cards are clicked one by one; the panel that opens on the right has the stars, the
# headline, the full text, the full name and the city.  Rules that keep the data correct:
#   * a card that already shows stars is NOT clicked (nothing is missing there);
#   * the panel is only accepted when it belongs to the clicked card: its excerpt text AND at least two of
#     name / city / date must agree.  A panel that does not match is discarded (the card then stays as it was),
#     so a review can never be written onto another person's card;
#   * the previous panel is closed (and checked closed) before the next card is clicked;
#   * the FULL name from the panel is written back too, so the same review found in several lists is
#     recognised as one review (topic lists show shortened names like 'SUJAN KUMA...').
# --------------------------------------------------------------------------- #
EXPAND_STATS = {"expanded": 0, "inline": 0, "photo_viewer": 0, "complete_review_panel": 0, "text_click": 0,
                "not_expanded": 0}
PANEL_STATS = {"read": 0, "failed": 0, "no_stars": 0, "from_cache": 0, "skipped_old": 0}
_PANEL_LOCK = threading.Lock()
_PANEL_CACHE = {}          # (name, city, date) -> panel data; shared by all browsers of this run

_PANEL_OPEN_JS = r"""
const norm=t=>(t||'').replace(/\s+/g,' ').trim();
const shown=e=>!!(e.offsetWidth||e.offsetHeight||e.getClientRects().length);
return [...document.querySelectorAll('span,div,p,h1,h2,h3')].some(e=>e.children.length===0&&/^complete review$/i.test(norm(e.textContent))&&shown(e));"""

_CLOSE_PANEL_JS = r"""
const shown=e=>!!(e.offsetWidth||e.offsetHeight||e.getClientRects().length);
const sels='[aria-label*="close" i],[aria-label*="back" i],[title*="close" i],button[class*="close" i]';
const c=[...document.querySelectorAll(sels)].filter(shown)[0];
if(c){c.click();return 'button';}
const x=[...document.querySelectorAll('span,div,button')].find(e=>e.children.length===0&&shown(e)&&/^(×|✕|✖|x)$/i.test((e.textContent||'').trim()));
if(x){x.click();return 'x';}
return '';"""

# Tag every star-less review card that has not been handled yet.
# Returns [{id, core, name, city, date, combined}]
_PANEL_TAG_JS = r"""
const norm=t=>(t||'').replace(/\s+/g,' ').trim();
const dec=t=>String(t||'').replace(/&amp;/g,'&').replace(/&quot;/g,'"').replace(/&#39;/g,"'");
const all=!!arguments[0], limit=arguments[1]||60; let nextId=arguments[2]||5000;
const shown=e=>!!(e.offsetWidth||e.offsetHeight||e.getClientRects().length);
const VER=/^[\W_]*(certified buyer|verified purchase)/i, RATE=/^[1-5](\.0)?$/;
const SEP=/^([•·|]+|(read\s+)?more|helpful.*)$/i;
const DATEFULL=/^[\W_]*(?:(?:certified buyer|verified purchase)[\W_]*)?(just now|(?:\d+|an?)\s+(?:second|minute|hour|day|week|month|year)s?\s+ago|today|yesterday|[A-Za-z]{3,9}\.?,?\s+\d{1,2},?\s*\d{4}|[A-Za-z]{3,9}\.?,?\s+\d{4})[\W_]*$/i;
const verCount=n=>((n.innerText||'').match(/verified purchase|certified buyer/gi)||[]).length;
const hdr=[...document.querySelectorAll('span,div,p,h1,h2,h3')].find(e=>e.children.length===0&&/^complete review$/i.test(norm(e.textContent))&&shown(e));
let panelRoot=null;
if(hdr){panelRoot=hdr; for(let i=0;i<6&&panelRoot.parentElement;i++){panelRoot=panelRoot.parentElement; if(/(certified buyer|verified purchase)/i.test(panelRoot.innerText||''))break;}}
const marks=[...document.querySelectorAll('span,div,p')].filter(e=>e.children.length===0&&shown(e)&&VER.test(norm(e.textContent)));
const seen=new Set(), out=[];
for(const m of marks){
  if(out.length>=limit) break;
  if(panelRoot&&panelRoot.contains(m)) continue;
  let n=m, card=null;
  for(let i=0;i<12&&n.parentElement;i++){n=n.parentElement; const c=verCount(n); if(c===1) card=n; else if(c>1) break;}
  if(!card||seen.has(card)||card.hasAttribute('data-fk-panel-done')) continue;
  seen.add(card);
  const cl=[...card.querySelectorAll('span,div,p')].filter(e=>e.children.length===0&&norm(e.textContent));
  const texts=cl.map(e=>norm(e.textContent));
  if(!all && texts.slice(0,3).some(t=>RATE.test(t))) continue;          // stars are already on the card: no click needed
  let ci=texts.findIndex((t,i)=>i>0&&/^,\s*\S/.test(t)), ni=-1, name='', city='', combined=false;
  if(ci>0){ ni=ci-1; name=texts[ni]; city=texts[ci].replace(/^,\s*/,''); }
  else { const vi=texts.findIndex(t=>VER.test(t)); if(vi>0){ ni=vi-1; const t=texts[ni], k=t.lastIndexOf(',');
           if(k>0){name=t.slice(0,k).trim(); city=t.slice(k+1).trim(); combined=true;} else name=t; } }
  if(ni<=0) continue;                                                      // layout not understood: never guess
  const exs=cl.slice(0,ni).filter((e,i)=>texts[i]&&!SEP.test(texts[i]));
  if(!exs.length) continue;
  const di=texts.findIndex(t=>DATEFULL.test(t));
  const date=di>=0?DATEFULL.exec(texts[di])[1]:'';
  const segs=exs.map(e=>dec(norm(e.textContent))).join(' ').split(/\.\.\.|…/).map(x=>x.trim()).filter(x=>x.length>=3);
  segs.sort((a,b)=>b.length-a.length);
  const core=(segs[0]||dec(norm(exs[0].textContent))).slice(0,60);
  const id=String(nextId++);
  card.setAttribute('data-fk-card',id);
  exs.forEach(e=>e.setAttribute('data-fk-ex',id));
  exs[0].setAttribute('data-fk-click',id);
  cl[ni].setAttribute('data-fk-name',id);
  if(ci>0) cl[ci].setAttribute('data-fk-city',id);
  out.push({id:id, core:core, name:name, city:city, date:date, combined:combined});
}
return out;"""

# Read the open 'Complete Review' panel and check that it belongs to the clicked card.
# args: core, name, city, date (all from the card).  match:false = a different (or not yet updated) panel.
_PANEL_FULL_JS = r"""
const norm=t=>(t||'').replace(/\s+/g,' ').trim();
const dec=t=>String(t||'').replace(/&amp;/g,'&').replace(/&quot;/g,'"').replace(/&#39;/g,"'");
const al=t=>dec(norm(t)).toLowerCase().replace(/[^\p{L}\p{N}]/gu,'');
const shown=e=>!!(e.offsetWidth||e.offsetHeight||e.getClientRects().length);
const hdr=[...document.querySelectorAll('span,div,p,h1,h2,h3')].find(e=>e.children.length===0&&/^complete review$/i.test(norm(e.textContent))&&shown(e));
if(!hdr) return {found:false};
let root=hdr; for(let i=0;i<6&&root.parentElement;i++){root=root.parentElement; if(/(certified buyer|verified purchase)/i.test(root.innerText||''))break;}
const leaves=[...root.querySelectorAll('*')].filter(e=>e.children.length===0&&norm(e.textContent)&&!/^(script|style)$/i.test(e.tagName));
const texts=leaves.map(e=>norm(e.textContent)).filter(t=>!/^complete review$/i.test(t));
// ---- stars: five <canvas> elements; a filled star is coloured (green/amber/red), an empty one is grey
const colouredPx=(c)=>{try{const ctx=c.getContext('2d'); if(!ctx) return null;
  const d=ctx.getImageData(0,0,c.width,c.height).data; let n=0,r=0,g=0,b=0;
  for(let i=0;i<d.length;i+=4){ if(d[i+3]>128){n++;r+=d[i];g+=d[i+1];b+=d[i+2];} }
  if(!n) return false; r/=n;g/=n;b/=n; return (Math.max(r,g,b)-Math.min(r,g,b))>40;}catch(_){return null;}};
let stars=null, starsHow='';
const cvs=[...root.querySelectorAll('canvas')].filter(shown).slice(0,5);
if(cvs.length===5){
  const flags=cvs.map(colouredPx);
  if(flags.every(f=>f!==null)){ const n=flags.filter(Boolean).length; if(n>=1){stars=n; starsHow='canvas';} }
}
if(stars===null){
  const colorful=c=>{const m=/rgba?\((\d+),\s*(\d+),\s*(\d+)/.exec(c||''); if(!m) return false; const r=+m[1],g=+m[2],b=+m[3]; return Math.max(r,g,b)-Math.min(r,g,b)>40;};
  const colorOf=el=>{const p=el.querySelector&&el.querySelector('path,polygon,circle'); const s=getComputedStyle(p||el);
    return (s.fill&&s.fill!=='none')?s.fill:(s.color||s.backgroundColor);};
  const groups=new Map();
  [...root.querySelectorAll('svg,img')].filter(shown).forEach(el=>{const p=el.parentElement; if(!groups.has(p)) groups.set(p,[]); groups.get(p).push(el);});
  for(const [p,g] of groups){ if(g.length===5){ const n=g.filter(el=>colorful(colorOf(el))).length; if(n>=1){stars=n; starsHow='svg/img';} break; } }
}
// ---- text: [rating] [headline] [body] [name] [, city] [vote counts] [Certified Buyer] [date]
const DATEFULL=/^[\W_]*(?:(?:certified buyer|verified purchase)[\W_]*)?(just now|(?:\d+|an?)\s+(?:second|minute|hour|day|week|month|year)s?\s+ago|today|yesterday|[A-Za-z]{3,9}\.?,?\s+\d{1,2},?\s*\d{4}|[A-Za-z]{3,9}\.?,?\s+\d{4})[\W_]*$/i;
const isVer=t=>/^[\W_]*(certified buyer|verified purchase)/i.test(t);
const isNum=t=>/^\d{1,6}(\.0)?$/.test(t);
let cut=texts.findIndex(t=>isVer(t)||DATEFULL.test(t)); if(cut<0) cut=texts.length;
const pre=texts.slice(0,cut);
const num=(pre.length&&/^[1-5](\.0)?$/.test(pre[0]))?pre[0]:null;
let head, name='', city='';
const ci=pre.findIndex((t,i)=>i>0&&/^,/.test(t));
if(ci>=1){ head=pre.slice(0,ci-1); name=pre[ci-1]; city=pre[ci].replace(/^,\s*/,''); }
else { const x=pre.filter(t=>!isNum(t)); head=x.slice(0,-1); name=x.length?x[x.length-1]:'';
       const k=name.lastIndexOf(','); if(k>0){city=name.slice(k+1).trim(); name=name.slice(0,k).trim();} }
if(stars===null && num) stars=parseInt(num);
head=head.filter(t=>!isNum(t)&&!/^[•·|]+$/.test(t));
const title=head.length>=2?head[0]:'', body=head.length>=2?head.slice(1).join(' '):(head[0]||'');
const dl=texts.find(t=>DATEFULL.test(t)); const pDate=dl?DATEFULL.exec(dl)[1]:'';
// ---- is this panel really the clicked card's review?
const A=arguments, core=al(A[0]||'').slice(0,30);
const nm=al(String(A[1]||'').replace(/(\.\.\.|…)\s*$/,'')), ct=al(A[2]||''), dt=al(A[3]||'');
const pn=al(name), pc=al(city), pd=al(pDate);
const excerptOk=!!core && al(head.join(' ')).includes(core);
const nameOk=!!nm && !!pn && (pn.startsWith(nm)||nm.startsWith(pn));
const cityOk=!!ct && !!pc && (pc===ct||pc.startsWith(ct)||ct.startsWith(pc));
const dateOk=!!dt && !!pd && pd===dt;
const agree=(nameOk?1:0)+(cityOk?1:0)+(dateOk?1:0);
if(!(excerptOk && agree>=2)) return {found:true,match:false};
const out={found:true,match:true,stars:stars,starsHow:starsHow,title:title,body:body,name:name,city:city,date:pDate};
if(stars===null) out.html=(root.outerHTML||'').replace(/\s+/g,' ').slice(0,1800);
return out;"""

# Write the panel's rating / headline / body / full name / city back into the card.
_PANEL_APPLY_JS = r"""
const id=arguments[0], rating=arguments[1], title=arguments[2], body=arguments[3], name=arguments[4], city=arguments[5], combined=!!arguments[6];
const card=document.querySelector('[data-fk-card="'+id+'"]'); if(!card) return false;
const exs=[...card.querySelectorAll('[data-fk-ex="'+id+'"]')]; if(!exs.length) return false;
const mk=(t,hide)=>{const s=document.createElement('span'); s.textContent=t; s.setAttribute('data-fk-injected','1'); if(hide) s.style.display='none'; return s;};
const first=exs[0], p=first.parentNode;
if(rating) p.insertBefore(mk(String(rating),true),first);
if(title)  p.insertBefore(mk(title,false),first);
if(body)   p.insertBefore(mk(body,false),first);
exs.forEach(e=>e.remove());
const nm=card.querySelector('[data-fk-name="'+id+'"]');
if(nm&&name) nm.textContent=(combined&&city)?(name+', '+city):name;
const ct=card.querySelector('[data-fk-city="'+id+'"]');
if(ct&&city) ct.textContent=', '+city;
card.setAttribute('data-fk-panel-done','1'); return true;"""

_PANEL_DONE_JS = ("const c=document.querySelector('[data-fk-card=\"'+arguments[0]+'\"]');"
                  "if(c) c.setAttribute('data-fk-panel-done','1'); return true;")


def _alnum(text):
    """Letters and digits only, lower case (matches the JavaScript comparison)."""
    t = str(text or "").replace("&amp;", "&").replace("&quot;", '"').replace("&#39;", "'")
    return re.sub(r"[\W_]+", "", t.lower())


class LivePage:
    """Selenium-backed implementation of the page interface used by fk_collect."""

    def __init__(self, driver, settings, diag_dir, selectors=None):
        self.driver, self.settings, self.diag_dir = driver, settings, diag_dir
        self.selectors = selectors or {}
        self.reviews_url = ""          # the reviews page this browser opened (used by reload_reviews)
        self._snapped = set()          # failure snapshots already taken (one per tag per browser)
        self._next_card_id = 1

    # -- basic state -------------------------------------------------------
    @property
    def url(self):
        try:
            return self.driver.current_url
        except WebDriverException:
            return ""

    @property
    def title(self):
        try:
            return self.driver.title
        except WebDriverException:
            return ""

    def text(self):
        return page_text(self.driver)

    def html(self):
        return self.driver.page_source

    def date_count(self):
        """Count review entries, including entries whose dates are absolute."""
        return self.review_count()

    def review_count(self):
        """Number of review cards in the DOM.

        Fast path: count the configured review blocks with one tiny JS call instead of re-parsing the
        whole page source (which got slower with every scroll round). Falls back to the full parser
        when the configured selector matches nothing (e.g. topic cards or a changed layout)."""
        try:
            blocks = (self.selectors or {}).get("review_block") or []
            for css in blocks:
                n = int(self.driver.execute_script("return document.querySelectorAll(arguments[0]).length", css) or 0)
                if n:
                    return n
            if self.selectors:
                return len(parse_reviews_detailed(self.html(), self.selectors)["reviews"])
            return int(self.driver.execute_script(_DATE_COUNT_JS) or 0)
        except Exception:
            return 0

    def wait_for_review_entries(self, timeout):
        end = time.time() + timeout
        while time.time() < end:
            count = self.review_count()
            if count > 0:
                return count
            time.sleep(0.5)
        return self.review_count()

    # -- actions -----------------------------------------------------------
    def expand_more(self):
        try:
            n = int(self.driver.execute_script(_EXPAND_JS) or 0)
        except WebDriverException:
            return 0
        if n:
            time.sleep(0.6)
        # topic lists: click every star-less review card and read its 'Complete Review' panel
        if self.settings.get("panel_enrich_cards", True):
            try:
                n += self._enrich_from_panel()
            except WebDriverException as exc:
                if "invalid session" in str(exc).lower():
                    raise
                log.debug("panel enrichment interrupted: %s", str(exc)[:100])
        return n

    # -- Complete Review panel ---------------------------------------------
    def _js(self, script, *args):
        return self.driver.execute_script(script, *args)

    def _before_window(self, date_text):
        """True when the card's date is certainly BEFORE the requested start date (such reviews are dropped
        from the report anyway, so they are not worth a click)."""
        start = self.settings.get("start_date")
        if not start or not self.settings.get("panel_skip_out_of_range", True) or not date_text:
            return False
        try:
            from fk_parsing import parse_iso_date, parse_review_date
            latest = parse_review_date(date_text)["latest"]
            return latest is not None and latest < parse_iso_date(start)
        except Exception:
            return False

    def _press_escape(self):
        try:
            from selenium.webdriver.common.action_chains import ActionChains
            from selenium.webdriver.common.keys import Keys
            ActionChains(self.driver).send_keys(Keys.ESCAPE).perform()
        except WebDriverException:
            pass

    def _panel_is_open(self):
        try:
            return bool(self._js(_PANEL_OPEN_JS))
        except WebDriverException:
            return False

    def _close_panel(self, url_before):
        """Close the panel and make sure it is really gone before the next card is clicked."""
        for step in range(4):
            if not self._panel_is_open():
                break
            if step == 0:
                self._press_escape()
            else:
                try:
                    self._js(_CLOSE_PANEL_JS)
                except WebDriverException:
                    pass
            time.sleep(0.5)
        if self.url != url_before:                       # the panel was a page of its own: go back to the list
            try:
                self.driver.back()
                time.sleep(1.5)
            except WebDriverException:
                pass
        return not self._panel_is_open()

    def _click_css(self, css):
        """Scroll to the element, move the mouse onto it and click (script click as fallback)."""
        try:
            from selenium.webdriver.common.action_chains import ActionChains
            self.driver.execute_script(
                "const e=document.querySelector(arguments[0]); if(e) e.scrollIntoView({block:'center'});", css)
            time.sleep(0.2)
            el = self.driver.find_element(By.CSS_SELECTOR, css)
            ActionChains(self.driver).move_to_element(el).pause(0.1).click().perform()
            return True
        except WebDriverException:
            try:
                return bool(self.driver.execute_script(
                    "const e=document.querySelector(arguments[0]); if(!e) return false; e.click(); return true;", css))
            except WebDriverException:
                return False

    def _panel_open_and_read(self, c):
        """Click one card, read its panel, close it. Returns the panel data, or None when no panel that
        provably belongs to this card could be read (nothing is guessed)."""
        wait = max(float(self.settings.get("expand_wait_seconds", 3)), 4.0)
        url_before = self.url
        for _attempt in range(2):
            self._close_panel(url_before)                # never click while an earlier panel is still open
            if not self._click_css('[data-fk-click="%s"]' % c["id"]):
                continue
            end, data = time.time() + wait, None
            while time.time() < end:
                r = self._js(_PANEL_FULL_JS, c["core"], c["name"], c["city"], c["date"]) or {}
                if r.get("found") and r.get("match"):
                    data = r
                    break
                time.sleep(0.3)
            if data and data.get("stars") is None:        # the star canvases can be painted a moment later
                end2 = time.time() + 2.0
                while time.time() < end2:
                    time.sleep(0.3)
                    r2 = self._js(_PANEL_FULL_JS, c["core"], c["name"], c["city"], c["date"]) or {}
                    if r2.get("found") and r2.get("match") and r2.get("stars") is not None:
                        data = r2
                        break
            self._close_panel(url_before)
            if data and (data.get("body") or data.get("title")):
                if data.get("stars") is None and not getattr(LivePage, "_star_debug_logged", False):
                    LivePage._star_debug_logged = True
                    log.info("panel star rating not found. Panel HTML (send this to fix the star reader): %s",
                             data.get("html"))
                return data
        return None

    def _cache_lookup(self, c):
        """The same review seen in another list: reuse its panel data, but only when the excerpt really
        belongs to that review."""
        key = (_alnum(c["name"]), _alnum(c["city"]), _alnum(c["date"]))
        with _PANEL_LOCK:
            data = _PANEL_CACHE.get(key)
        if not data:
            return None
        core = _alnum(c["core"])[:30]
        if core and core in _alnum(f"{data.get('title', '')} {data.get('body', '')}"):
            return data
        return None

    def _enrich_from_panel(self):
        """Handle EVERY star-less review card that is on the page and not handled yet (in batches of
        panel_max_per_round, within panel_round_seconds). One failing card never skips the cards after it."""
        limit = int(self.settings.get("panel_max_per_round", 60))
        budget_end = time.time() + float(self.settings.get("panel_round_seconds", 240))
        done = 0
        for _batch in range(60):
            if time.time() > budget_end:
                break
            cards = self._js(_PANEL_TAG_JS, bool(self.settings.get("panel_all_cards", False)),
                             limit, self._next_card_id) or []
            if not cards:
                break
            self._next_card_id += len(cards) + 1
            for c in cards:
                rid = c["id"]
                try:
                    if self._before_window(c["date"]):
                        with _PANEL_LOCK:
                            PANEL_STATS["skipped_old"] += 1
                        self._js(_PANEL_DONE_JS, rid)
                        continue
                    data = self._cache_lookup(c)
                    cached = data is not None
                    if data is None:
                        if time.time() > budget_end:
                            break                          # the rest is picked up by the next call
                        data = self._panel_open_and_read(c)
                        if data:
                            key = (_alnum(c["name"]), _alnum(c["city"]), _alnum(c["date"]))
                            with _PANEL_LOCK:
                                _PANEL_CACHE[key] = data
                    if data:
                        self._js(_PANEL_APPLY_JS, rid, data.get("stars"), data.get("title", ""),
                                 data.get("body", ""), data.get("name", ""), data.get("city", ""),
                                 bool(c.get("combined")))
                        with _PANEL_LOCK:
                            PANEL_STATS["read"] += 1
                            PANEL_STATS["from_cache"] += 1 if cached else 0
                            if data.get("stars") is None:
                                PANEL_STATS["no_stars"] += 1
                        done += 1
                    else:
                        with _PANEL_LOCK:
                            PANEL_STATS["failed"] += 1
                        log.info("review card %s: no matching Complete Review panel (%r, %r, %r) - left unchanged",
                                 rid, c["core"][:30], c["name"], c["date"])
                        self._snapshot_once("panel_not_read")
                    self._js(_PANEL_DONE_JS, rid)           # never handle the same card twice
                except WebDriverException as exc:
                    if "invalid session" in str(exc).lower():
                        raise
                    log.debug("panel card %s interrupted: %s", rid, str(exc)[:100])
                    try:
                        self._js(_PANEL_DONE_JS, rid)
                    except WebDriverException:
                        pass
        return done

    def scroll_down(self):
        try:
            self.driver.execute_script(_SCROLL_JS)
        except WebDriverException as exc:
            log.debug("scroll failed: %s", exc)

    def has_more(self):
        """True while Flipkart's 'Hang on, loading content' sentinel is still on the page, i.e. the list
        has not really ended and a stalled load should be retried instead of accepted as the end."""
        try:
            return bool(self.driver.execute_script(
                "return [...document.querySelectorAll('div')].some(e=>e.children.length===0&&"
                "/loading content/i.test(e.textContent||''));"))
        except Exception:
            return False

    def clone(self):
        """A second, independent browser on the same reviews page (used to read several lists in parallel).
        It has its own Chrome profile (a profile folder cannot be shared by two running Chromes); the
        Flipkart cookies of this browser are copied over so a signed-in session carries across."""
        drv = make_driver(self.settings.get("headless", True), None, bool(self.settings.get("block_images", True)))
        pg = LivePage(drv, self.settings, self.diag_dir, self.selectors)
        pg.owns_driver = True
        try:
            try:
                cookies = self.driver.get_cookies()
                drv.get("https://www.flipkart.com/robots.txt")
                for c in cookies:
                    try:
                        drv.add_cookie({k: v for k, v in c.items() if k != "sameSite"})
                    except Exception:
                        pass
            except Exception:
                pass
            nav = pg.open_reviews(self.product_url)
            if not nav.get("reached"):
                raise RuntimeError("reviews page not reached: " + str(nav.get("reason"))[:80])
        except Exception:
            pg.close()
            raise
        return pg

    def close(self):
        if getattr(self, "owns_driver", False):
            try:
                self.driver.quit()
            except Exception:
                pass

    def _height(self):
        """Cheap page-height probe. Used so we do NOT re-parse the whole page source every 0.5 s."""
        try:
            return int(self.driver.execute_script("return document.body ? document.body.scrollHeight : 0") or 0)
        except WebDriverException:
            return 0

    def nudge_scroll(self):
        """Scroll UP a little, then back to the 'loading content' sentinel.
        Flipkart's loader fires when the sentinel ENTERS view. If it is already in view
        (e.g. a batch was slow), scrolling to the same spot again does nothing, so we
        move away and come back to re-trigger it."""
        try:
            self.driver.execute_script(_NUDGE_UP_JS)
            time.sleep(0.5)
            self.driver.execute_script(_SCROLL_JS)
        except WebDriverException as exc:
            log.debug("nudge scroll failed: %s", exc)

    def _scroll_top(self):
        try:
            self.driver.execute_script("window.scrollTo(0, 0);")
        except WebDriverException:
            pass

    def _chip_wait(self):
        """Seconds to keep looking for a chip before giving up (the row can render a moment late)."""
        return float(self.settings.get("chip_wait_seconds", 10))

    def _snapshot_once(self, tag):
        """Save HTML + screenshot of a failing page, once per tag per browser (see 'Diagnostics saved' in the log)."""
        if tag in self._snapped or not self.settings.get("snapshot_on_chip_failure", True):
            return
        self._snapped.add(tag)
        try:
            self.snapshot(tag)
        except Exception:
            pass

    def list_topics(self):
        """Topic chips on the reviews page, e.g. ['Overall', 'Sound Quality', 'Bass', ...]."""
        try:
            labels = self.driver.execute_script(_TOPICS_JS) or []
        except WebDriverException:
            return []
        return list(dict.fromkeys(l for l in labels if l))

    def _list_signature(self):
        """Fingerprint of the first few review cards (used to notice that a chip click swapped the list)."""
        try:
            d = parse_reviews_detailed(self.html(), self.selectors or {})
            return tuple((r["User Name"], r["Short Review"], r["Review Description"][:40])
                         for r in d["reviews"][:3])
        except Exception:
            return ()

    def _click_chip(self, label, group, strict=False, wait=None):
        """Click a chip in its own row, wait for the review list to change and settle.
        Returns True if the click landed. A list that looks identical afterwards is not an error
        (two sort orders can start with the same review).

        The chip row is looked for repeatedly for up to `chip_wait_seconds` (default 10): right after a
        page change it can be missing for a moment, and a single instant look used to fail the whole list."""
        before = self._list_signature()
        end = time.time() + (self._chip_wait() if wait is None else float(wait))
        clicked, scrolled = False, False
        while True:
            try:
                clicked = bool(self.driver.execute_script(_CLICK_CHIP_JS, label, list(group), bool(strict)))
            except WebDriverException as exc:
                log.warning("chip click '%s' failed: %s", label, str(exc)[:100])
                return False
            if clicked or time.time() >= end:
                break
            if not scrolled:                      # the chip row sits at the top of the page
                scrolled = True
                self._scroll_top()
            time.sleep(0.7)
        if not clicked:
            return False
        end = time.time() + 8
        while time.time() < end:                  # wait until the old list has been replaced
            time.sleep(0.5)
            now = self._list_signature()
            if now and now != before:
                break
        self._scroll_top()                        # restart the infinite-scroll sentinel
        self.wait_for_reviews(10)
        return True

    def select_topic(self, label):
        """Click a topic chip (Overall, Sound Quality, Bass, ...) and wait for its review list.

        First waits until the chip row really lists `label`; the click is then restricted to that row, so
        a stray piece of text with the same words (a review, a keyword chip) is never clicked by mistake.
        When the chip cannot be found, the chips that ARE on the page are logged and a screenshot is saved."""
        try:
            end = time.time() + self._chip_wait()
            topics, scrolled = [], False
            while True:
                topics = self.list_topics()
                if label in topics or time.time() >= end:
                    break
                if not scrolled:
                    scrolled = True
                    self._scroll_top()
                time.sleep(0.7)
            if label not in topics:
                log.info("topic chip '%s' not on the page; chip row shows: %s", label, topics[:12] or "nothing")
                self._snapshot_once(f"topic_{label}")
                return False
            if self._click_chip(label, topics, strict=True):
                return True
            self._snapshot_once(f"topic_{label}_click")
            return False
        except Exception as exc:
            log.warning("could not select topic '%s': %s", label, str(exc)[:100])
            return False

    def wait_for_change(self, prev_count, timeout, quiet=None):
        """Wait for the next batch of reviews after a scroll.

        Returns True as soon as new reviews appear. Returns False as soon as the page has been
        QUIET (height unchanged, even after re-nudging the scroll) for `quiet` seconds, which is how the
        end of a list shows itself - so finished lists are left in seconds instead of burning the full
        batch timeout. `timeout` is only the upper limit for a slow batch that is visibly still loading."""
        quiet = float(quiet if quiet is not None else self.settings.get("end_of_list_quiet_seconds", 6))
        timeout = max(timeout, quiet)
        start = time.time()
        end = start + timeout
        last_height = self._height()
        last_change = time.time()
        last_nudge = time.time()
        while time.time() < end:
            h = self._height()
            if h != last_height:
                last_height, last_change = h, time.time()
                if self.date_count() != prev_count:
                    time.sleep(0.8)  # let the batch finish rendering
                    return True
            if time.time() - last_change >= quiet:
                break                                   # nothing is loading: the end of this list
            if time.time() - last_nudge > 2.5:
                self.nudge_scroll()
                last_nudge = time.time()
            time.sleep(0.4)
        return self.date_count() != prev_count

    def click_latest(self):
        """Select the 'Latest' sort chip."""
        try:
            return self._click_chip("Latest", _SORT_GROUP)
        except Exception as exc:
            log.warning("could not click 'Latest': %s", str(exc)[:100])
            return False

    def select_sort_order(self, sort_order):
        """Select a sort sub-tab (Most Helpful / Latest / Positive / Negative) of the CURRENT topic.

        Returns True when the chip was clicked AND review cards are showing afterwards. The reason for
        a False is kept in self.last_page_navigation ('sort_control_not_found' means the chip row was
        missing; 'sort_selected_but_no_reviews' means the topic list is empty or could not be parsed)."""
        self.last_page_navigation = {"status": "sort_control_not_found", "review_blocks": 0}
        label = _SORT_LABELS.get(str(sort_order).strip().upper())
        if not label:
            return False
        try:
            if not self._click_chip(label, _SORT_GROUP):
                self._snapshot_once(f"sort_{label}")
                return False
            count = self.wait_for_review_entries(min(10, self.settings["page_wait_seconds"]))
            self.last_page_navigation = {
                "status": "loaded_with_reviews" if count else "sort_selected_but_no_reviews",
                "review_blocks": count,
            }
            if count <= 0:
                state, _ = classify_page(self.url, self.title, self.text(), 0)
                if state in ("blocked", "login_required", "not_found"):
                    self.last_page_navigation["status"] = state
                elif state == "empty":
                    self.last_page_navigation["status"] = "loaded_empty"
                return False
            log.info("Selected review sort %s through the page controls", sort_order)
            return True
        except Exception as exc:
            log.warning("could not select review sort %s: %s", sort_order, str(exc)[:100])
            return False

    def goto_page(self, url):
        """Navigate to a review page and record why it did/didn't yield review rows.

        The diagnostic intentionally stores no URL query, page text, or review data.
        """
        loaded = safe_get(self.driver, url, 1, self.settings["page_wait_seconds"])
        if not loaded:
            state, _ = classify_page(self.url, self.title, self.text(), 0)
            if state in ("blocked", "login_required", "not_found"):
                status = state
            else:
                status = "navigation_or_content_timeout"
            self.last_page_navigation = {"status": status, "review_blocks": 0}
            log.info("Pagination page probe: %s (review entries were not available)", status)
            return False

        count = self.wait_for_review_entries(self.settings["page_wait_seconds"])
        if count > 0:
            status = "loaded_with_reviews"
        else:
            state, _ = classify_page(self.url, self.title, self.text(), 0)
            status = {
                "blocked": "blocked",
                "login_required": "login_required",
                "not_found": "not_found",
                "empty": "loaded_empty",
            }.get(state, "loaded_without_review_entries")
        self.last_page_navigation = {"status": status, "review_blocks": count}
        log.info("Pagination page probe: %s (review entries=%d)", status, count)
        return count > 0

    def reload_reviews(self):
        """Reload the reviews page this browser started from, back to its default list, and wait until
        review cards AND the topic chip row are present again. Used by fk_collect to recover a browser whose
        page got into a bad state. Returns True when the page is usable. Never raises."""
        url = self.reviews_url or self.url
        if not url:
            return False
        try:
            if not safe_get(self.driver, url, 1, self.settings["page_wait_seconds"]):
                return False
            self.wait_for_reviews(self.settings["page_wait_seconds"])
            end = time.time() + self._chip_wait()
            while time.time() < end and not self.list_topics():
                time.sleep(0.5)
            return self.review_count() > 0
        except Exception as exc:
            log.warning("could not reload reviews page: %s", str(exc)[:100])
            return False

    def wait_for_reviews(self, timeout):
        """Wait until review dates appear and their count stabilizes."""
        end = time.time() + timeout
        previous_count = -1
        stable_checks = 0

        while time.time() < end:
            current_count = self.date_count()

            if current_count > 0 and current_count == previous_count:
                stable_checks += 1
                if stable_checks >= 3:
                    return current_count
            else:
                stable_checks = 0

            previous_count = current_count
            time.sleep(0.5)

        return self.date_count()

    def snapshot(self, tag):
        return dump_diagnostics(self.driver, self.diag_dir, tag)

    # -- navigation --------------------------------------------------------
    def open_reviews(self, product_url):
        """Open the reviews page. Returns {'reached','final_url','title','reason','reviews_in_dom'}."""
        self.product_url = product_url
        wait, retries = self.settings["page_wait_seconds"], self.settings["retries"]
        nav = {"reached": False, "final_url": "", "title": "", "reason": "", "reviews_in_dom": 0}

        def check(reason_prefix):
            n = self.wait_for_reviews(wait)
            nav.update(final_url=self.url, title=self.title, reviews_in_dom=n)
            on_reviews_url = "product-reviews" in nav["final_url"]
            summary_present = "ratings and" in self.text().lower()
            if on_reviews_url and (n > 0 or summary_present):
                nav["reached"] = True
                self.reviews_url = nav["final_url"]          # remembered for reload_reviews()
            elif not on_reviews_url:
                nav["reason"] = f"{reason_prefix}: redirected to {nav['final_url'][:90]}"
            else:
                nav["reason"] = f"{reason_prefix}: no review entries appeared within {wait}s"
            return nav["reached"]

        review_url = build_review_url(product_url)
        if review_url:
            if safe_get(self.driver, review_url, retries, wait):
                if check("direct reviews URL"):
                    return nav
            else:
                nav["reason"] = "direct reviews URL did not load"
        # Fallback: product page -> any link whose URL contains /product-reviews/
        if safe_get(self.driver, product_url, retries, wait):
            for a in self.driver.find_elements(By.CSS_SELECTOR, "a[href*='product-reviews']"):
                href = a.get_attribute("href")
                if href and safe_get(self.driver, href, retries, wait) and check("link from product page"):
                    return nav
            nav["reason"] = (nav["reason"] + "; " if nav["reason"] else "") + "no working reviews link on product page"
        else:
            nav["final_url"], nav["title"] = self.url, self.title
            nav["reason"] = (nav["reason"] + "; " if nav["reason"] else "") + "product page did not load"
        return nav


def collect_keyword_feedback(driver, review_url, selectors, settings, wait):
    """Best-effort keyword chips ('Sound', 'Battery' ...) -> positive/negative %. Never raises."""
    results = []
    try:
        labels = []
        for s in selectors.get("keyword_chip", []):
            try:
                labels += [e.text.strip() for e in driver.find_elements(By.CSS_SELECTOR, s) if e.text.strip()]
            except Exception:
                pass
        if not labels:  # tier 2: find the "...mention" heading and its short word-chips
            labels = driver.execute_script("""
                const leaves=[...document.querySelectorAll('body *')].filter(e=>e.children.length===0);
                const h=leaves.find(e=>/mention/i.test(e.textContent||'')&&(e.textContent||'').length<60);
                if(!h) return [];
                let node=h.parentElement;
                for(let i=0;i<5&&node;i++,node=node.parentElement){
                  const c=[...node.querySelectorAll('*')].filter(e=>e!==h&&e.children.length===0)
                    .map(e=>(e.textContent||'').trim())
                    .filter(t=>t.length>=3&&t.length<=30&&!/\\d/.test(t)&&!/mention/i.test(t));
                  if(c.length>=3) return [...new Set(c)];
                }
                return [];""") or []
        labels = list(dict.fromkeys(labels))[: settings["max_keyword_chips"]]
        for label in labels:
            try:
                if '"' in label:
                    continue
                if not safe_get(driver, review_url, 1, wait):
                    continue
                chips = _visible(driver, f'//*[normalize-space(text())="{label}"]')
                if not chips:
                    continue
                js_click(driver, chips[0])
                time.sleep(3)
                pos = neg = None
                for key, name in (("keyword_positive", "pos"), ("keyword_negative", "neg")):
                    for s in selectors.get(key, []):
                        try:
                            els = [e for e in driver.find_elements(By.CSS_SELECTOR, s) if e.is_displayed()]
                            if els:
                                val = els[0].text.strip()
                                pos, neg = (val, neg) if name == "pos" else (pos, val)
                                break
                        except Exception:
                            pass
                if pos is None or neg is None:
                    p2, n2 = parse_keyword_percentages(page_text(driver))
                    pos, neg = pos or p2, neg or n2
                if pos or neg:
                    results.append({"Keywords": label, "Positive Reviews": pos or "N/A",
                                    "Negative Reviews": neg or "N/A"})
            except Exception as exc:
                log.debug("keyword '%s' skipped: %s", label, exc)
    except Exception as exc:
        log.warning("Keyword feedback skipped: %s", exc)
    return results
