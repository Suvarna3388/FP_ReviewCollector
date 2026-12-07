# fk_panel_fix.py  -- drop-in fix for the "Complete Review" panel step of fk_browser.LivePage
#
# HOW TO USE (one line, nothing else in fk_browser.py / fk_collect.py has to change):
#     put this file next to fk_browser.py and add, at the very END of fk_browser.py:
#         import fk_panel_fix  # noqa  (patches LivePage)
#
# What it fixes (all seen in your dumps / workbook):
#  1. Cards were tagged with ids that collided with the "truncated review" pass (data-fk-card="1" on two
#     different elements) and with stale attributes React keeps on recycled nodes. New, separate attributes
#     (data-fk-pcard / data-fk-pex / data-fk-pclick) + a global counter + a content-hash "done" marker.
#  2. The panel was only recognised by an exact leaf "Complete Review" and only by one click method.
#     Now: header match is tolerant, there is a structural fallback (any visible block outside the list that
#     holds this reviewer's name + excerpt + "Certified Buyer"), and 3 different click methods are tried.
#  3. A panel that did not close made every following card fail (stale panel). Closing is now verified
#     (Esc -> close button -> backdrop -> back) and the next card is only opened when the panel is gone.
#  4. driver.back() could walk past the reviews page to the browser start page (your Google screenshot).
#     back() is now used only as a last resort and the URL is checked afterwards.
#  5. The photo-viewer step opened OTHER people's photo galleries (Mar 2024 reviews) -> switched off.
#  6. Failed panels now save HTML + screenshot WITH THE PANEL OPEN (panel_open_unreadable_*.html/png).
#  7. Time budget for the panel pass raised (default 900 s) and failing cards no longer spin the loop.
#  A review is only left as N/A when its panel truly cannot be read after 3 tries.
import logging
import re
import time

from selenium.common.exceptions import WebDriverException

import fk_browser
from fk_browser import (EXPAND_STATS, PANEL_STATS, _EXPAND_JS, _EXPAND_LOCK, _CLOSE_OVERLAY_JS, LivePage)

log = logging.getLogger("fk")

# keep the original photo finder for the guarded photo step below (it only looks INSIDE one review card)
_MEDIA_JS = fk_browser._TAG_MEDIA_JS.replace("data-fk-card", "data-fk-phc")
# photo viewer step opened other reviews' galleries: never find "photos" to click
fk_browser._TAG_MEDIA_JS = "return 0;"
# the original scan slices review text with .slice(0,40): an emoji cut in half makes chromedriver fail with
# "cannot deserialize the result value" and shows up as a '?' box in the workbook -> slice by code points
fk_browser._TRUNC_SCAN_JS = fk_browser._TRUNC_SCAN_JS.replace(
    "bt.slice(0,40)", "Array.from(bt).slice(0,40).join('').toWellFormed()")

_COMMON = r"""
const norm=t=>(t||'').replace(/\s+/g,' ').trim();
const sq=t=>norm(t).toLowerCase().replace(/&#?\w+;/g,'').replace(/[^\p{L}\p{N}]/gu,'');
const shown=e=>!!(e.offsetWidth||e.offsetHeight||e.getClientRects().length);
const VERRE=/(certified buyer|verified purchase)/i;
const wf=s=>{s=s||'';return s.toWellFormed?s.toWellFormed():s;};
const cps=(s,n)=>wf(Array.from(s||'').slice(0,n).join(''));   // slice by code points: never splits an emoji
const hash=s=>{let h=0;for(let i=0;i<s.length;i++)h=(h*31+s.charCodeAt(i))|0;return String(h);};
const panelHeader=()=>[...document.querySelectorAll('span,div,p,h1,h2,h3')]
  .find(e=>e.children.length===0&&/complete\s+review/i.test(norm(e.textContent))&&shown(e));
"""

# ---- tag every star-less review card (topic lists) ---------------------------------------------------
_TAG_JS = _COMMON + r"""
const limit=arguments[0]||60, all=!!arguments[1];
window.__fkSeq=window.__fkSeq||1;
const VER=/^[\W_]*(certified buyer|verified purchase)/i, RATE=/^[1-5](\.0)?$/;
const SKIP=/^([\u2022\u00b7|]+|(read\s+)?more|helpful.*|,.*|[\W_]*(certified buyer|verified purchase).*|[\W_]*(just now|(\d+|an?)\s+(second|minute|hour|day|week|month|year)s?\s+ago|today|yesterday)[\W_]*)$/i;
const verCount=n=>((n.innerText||'').match(/verified purchase|certified buyer/gi)||[]).length;
const hdr=panelHeader(); let panelRoot=null;
if(hdr){panelRoot=hdr;for(let i=0;i<8&&panelRoot.parentElement;i++){panelRoot=panelRoot.parentElement;if(VERRE.test(panelRoot.innerText||''))break;}}
const marks=[...document.querySelectorAll('span,div,p')].filter(e=>e.children.length===0&&shown(e)&&VER.test(norm(e.textContent)));
const seen=new Set(), out=[];
for(const m of marks){
  if(out.length>=limit) break;
  if(panelRoot&&panelRoot.contains(m)) continue;
  let n=m, card=null;
  for(let i=0;i<12&&n.parentElement;i++){
    n=n.parentElement;
    if(n.hasAttribute&&n.hasAttribute('data-item-key')) break;     // never climb into the list item wrapper
    const c=verCount(n); if(c===1) card=n; else if(c>1) break;
  }
  if(!card||seen.has(card)) continue; seen.add(card);
  const key=cps(norm(card.innerText),160);
  if(card.getAttribute('data-fk-pdone')===hash(key)) continue;       // done AND content unchanged (React recycles nodes)
  if(card.querySelector('[data-fk-injected]')) continue;
  const cl=[...card.querySelectorAll('span,div,p')].filter(e=>e.children.length===0);
  const firstTxt=cl.find(e=>norm(e.textContent));
  if(!all&&firstTxt&&RATE.test(norm(firstTxt.textContent))) continue;  // card already shows stars
  const ex=cl.find(e=>{const t=norm(e.textContent);return t&&!SKIP.test(t)&&!RATE.test(t);});
  if(!ex) continue;
  const id=String(window.__fkSeq++);
  card.setAttribute('data-fk-pcard',id); ex.setAttribute('data-fk-pex',id);
  const w=ex.closest('[style*="cursor: pointer"],[style*="cursor:pointer"]'); if(w) w.setAttribute('data-fk-pclick',id);
  const rawEx=norm(ex.textContent).replace(/&amp;/g,'&').replace(/&quot;/g,'"');
  let pf=rawEx.replace(/^(\.\.\.|\u2026)\s*/,'').split(/\.\.\.|\u2026/)[0].trim();
  if(pf.length<6) pf=rawEx.replace(/(\.\.\.|\u2026)\s*$/,'').trim();
  const exi=cl.indexOf(ex), tx=cl.map(e=>norm(e.textContent));
  let vi=tx.findIndex(t=>VER.test(t)); if(vi<0) vi=tx.length;
  let ni=-1;
  for(let k=exi+1;k<vi;k++){ if(/^,/.test(tx[k])){ni=k-1;break;} }
  if(ni<=exi){ni=-1;for(let k=vi-1;k>exi;k--){if(tx[k]&&!SKIP.test(tx[k])&&!RATE.test(tx[k])&&!/^\d+$/.test(tx[k])){ni=k;break;}}}
  let nm='';
  if(ni>exi){ nm=tx[ni].split(',')[0].trim();
    for(let k=exi+1;k<ni;k++){ if(tx[k]) cl[k].setAttribute('data-fk-pcont',id); } }
  out.push({id:id,prefix:cps(pf,30),name:wf(nm),key:key});
}
return out;"""

# ---- cut-off reviews WITH stars (Overall list): full text through the review's own photo -------------------
_PHOTO_TAG_JS = _COMMON + r"""
window.__fkPh=window.__fkPh||1;
const RATE=/^[1-5](\.0)?\s*\u2605?$/, ELL=/(\.\.\.|\u2026)\s*$/, MORE=/^(\.\.\.|\u2026)?\s*(read\s+)?more$/i;
const DATE=/(just now|(\d+|an?)\s+(second|minute|hour|day|week|month|year)s?\s+ago|today|yesterday|[A-Za-z]{3,9},?\s+\d{4})/i;
const verCount=n=>((n.innerText||'').match(/verified purchase|certified buyer/gi)||[]).length;
const marks=[...document.querySelectorAll('span,div,p')].filter(e=>e.children.length===0&&shown(e)&&/^[\W_]*(certified buyer|verified purchase)/i.test(norm(e.textContent)));
const seen=new Set(), out=[];
for(const m of marks){
  let n=m, card=null;
  for(let i=0;i<12&&n.parentElement;i++){n=n.parentElement;const c=verCount(n);if(c===1)card=n;else if(c>1)break;}
  if(!card||seen.has(card)) continue; seen.add(card);
  const sig=hash(norm(card.innerText));
  if(card.getAttribute('data-fk-phdone')===sig) continue;
  const cl=[...card.querySelectorAll('span,div,p')].filter(e=>e.children.length===0&&norm(e.textContent));
  if(!cl.slice(0,3).some(e=>RATE.test(norm(e.textContent)))) continue;
  let ex=cl.filter(e=>ELL.test(norm(e.textContent))&&norm(e.textContent).length>60).sort((a,b)=>b.textContent.length-a.textContent.length)[0];
  const mi=cl.findIndex(e=>MORE.test(norm(e.textContent)));
  if(!ex&&mi>0&&norm(cl[mi-1].textContent).length>60) ex=cl[mi-1];
  if(!ex) continue;
  const ci=cl.findIndex(e=>/^,/.test(norm(e.textContent)));
  const dates=cl.map(e=>DATE.exec(norm(e.textContent))).filter(Boolean);
  const id=String(window.__fkPh++);
  card.setAttribute('data-fk-phc',id); ex.setAttribute('data-fk-phex',id);
  const vis=norm(ex.textContent).replace(/(\.\.\.|\u2026)\s*(more)?\s*$/i,'').trim();
  out.push({id:id,vis:vis,name:ci>0?norm(cl[ci-1].textContent):'',date:dates.length?dates[dates.length-1][1]:'',key:cps(norm(card.innerText),200)});
}
return out;"""

# The open viewer must show THIS review: same first 60 characters AND the same reviewer name.
_PHOTO_READ_JS = _COMMON + r"""
const id=arguments[0], vis=sq(arguments[1]), name=sq(arguments[2]);
const card=document.querySelector('[data-fk-phc="'+id+'"]');
const outside=[...document.querySelectorAll('span,div,p')].filter(e=>!(card&&(card.contains(e)||e.contains(card)))&&shown(e));
const head=vis.slice(0,60);
const hits=outside.filter(e=>{const t=sq(e.textContent);return t.startsWith(head)&&t.length>vis.length+3&&!/(\.\.\.|\u2026|more)\s*$/i.test(norm(e.textContent));})
  .sort((a,b)=>a.textContent.length-b.textContent.length);
if(!hits.length) return '';
if(name && !outside.some(e=>e.children.length===0&&sq(e.textContent).startsWith(name))) return '';
return norm(hits[0].textContent);"""

_PHOTO_STORE_JS = _COMMON + r"""
const card=document.querySelector('[data-fk-phc="'+arguments[0]+'"]'); if(!card) return false;
const sig=hash(norm(card.innerText));
card.setAttribute('data-fk-phdone',sig);
if(arguments[1]) card.setAttribute('data-fk-full',JSON.stringify({id:arguments[0],body:arguments[1],sig:sig}));
return true;"""


# ---- click methods: 0 = (done in Python, real mouse), 1 = wrapper .click(), 2 = full pointer sequence --------
_CLICK_JS = r"""
const id=arguments[0], mode=arguments[1];
const ex=document.querySelector('[data-fk-pex="'+id+'"]'); if(!ex) return false;
const w=document.querySelector('[data-fk-pclick="'+id+'"]')||ex.parentElement||ex;
w.scrollIntoView({block:'center'});
if(mode===1){ w.click(); return true; }
const r=ex.getBoundingClientRect(), x=r.left+Math.min(r.width/2,40), y=r.top+r.height/2;
for(const t of ['pointerdown','mousedown','pointerup','mouseup','click']){
  const T=(t.startsWith('pointer')&&window.PointerEvent)?PointerEvent:MouseEvent;
  ex.dispatchEvent(new T(t,{bubbles:true,cancelable:true,view:window,clientX:x,clientY:y,button:0}));
}
return true;"""

_PANEL_OPEN_JS = _COMMON + r"""
if(panelHeader()) return true;
for(const e of document.querySelectorAll('div,aside,section')){
  let s=null; try{s=getComputedStyle(e);}catch(_){continue;}
  if((s.position==='fixed'||e.getAttribute('role')==='dialog'||e.getAttribute('aria-modal')==='true')
     &&e.offsetWidth>250&&e.offsetHeight>250&&VERRE.test(e.innerText||'')) return true;
}
return false;"""

# ---- read the open panel: stars (canvas colour count), headline, body, name, city ------------------------------
_READ_JS = _COMMON + r"""
const id=arguments[0], prefix=arguments[1]||'', name=arguments[2]||'';
const card=document.querySelector('[data-fk-pcard="'+id+'"]');
const pq=sq(prefix).slice(0,18), nq=sq(name), nq8=nq.slice(0,8);
const verCount=n=>((n.innerText||'').match(/verified purchase|certified buyer/gi)||[]).length;
let root=null;
const hdr=panelHeader();
if(hdr&&!(card&&card.contains(hdr))){
  root=hdr; for(let i=0;i<8&&root.parentElement;i++){root=root.parentElement;if(VERRE.test(root.innerText||''))break;}
}
if(!root){   // structural fallback: a visible block OUTSIDE the list card that holds this reviewer
  const c=[...document.querySelectorAll('div,section,aside')].filter(e=>shown(e)&&card&&!e.contains(card)&&!card.contains(e)
     &&verCount(e)===1&&(!pq||sq(e.innerText).includes(pq))&&(!nq8||sq(e.innerText).includes(nq8)))
     .sort((a,b)=>(a.innerText||'').length-(b.innerText||'').length);
  root=c[0]||null;
}
if(!root) return {found:false};
const leaves=[...root.querySelectorAll('*')].filter(e=>e.children.length===0&&norm(e.textContent)&&!/^(script|style)$/i.test(e.tagName));
const MORE=/^(\.\.\.|…)?\s*(read\s+)?more$/i;
const texts=leaves.map(e=>norm(e.textContent)).filter(t=>!/^complete\s+review$/i.test(t)&&!MORE.test(t));
const joined=sq(texts.join(' '));
if(pq&&!joined.includes(pq)) return {found:true,match:false};          // panel still shows a different review
if(pq.length<6&&nq.length<4) return {found:true,match:false};
if(nq8.length>=4&&!joined.includes(nq8)) return {found:true,match:false};
const colouredPx=c=>{try{const ctx=c.getContext('2d');if(!ctx)return null;const d=ctx.getImageData(0,0,c.width,c.height).data;
  let n=0,r=0,g=0,b=0;for(let i=0;i<d.length;i+=4){if(d[i+3]>128){n++;r+=d[i];g+=d[i+1];b+=d[i+2];}}
  if(!n)return null;r/=n;g/=n;b/=n;return (Math.max(r,g,b)-Math.min(r,g,b))>40;}catch(_){return null;}};
let stars=null,how='';
const cvs=[...root.querySelectorAll('canvas')].filter(shown).slice(0,5);
if(cvs.length===5){const f=cvs.map(colouredPx);if(f.every(x=>x!==null)){const n=f.filter(Boolean).length;if(n>=1){stars=n;how='canvas';}}}
if(stars===null){
  const colorOf=el=>{const p=el.querySelector&&el.querySelector('path,polygon,circle');const s=getComputedStyle(p||el);return (s.fill&&s.fill!=='none')?s.fill:(s.color||s.backgroundColor);};
  const coloured=c=>{const m=/rgba?\((\d+),\s*(\d+),\s*(\d+)/.exec(c||'');return !!m&&Math.max(+m[1],+m[2],+m[3])-Math.min(+m[1],+m[2],+m[3])>40;};
  const groups=new Map();
  [...root.querySelectorAll('svg,img')].filter(shown).forEach(el=>{const p=el.parentElement;if(!groups.has(p))groups.set(p,[]);groups.get(p).push(el);});
  for(const [p,g] of groups){if(g.length===5){const n=g.filter(el=>coloured(colorOf(el))).length;if(n>=1){stars=n;how='svg/img';}break;}}
}
if(stars===null){
  for(const el of root.querySelectorAll('[aria-label],[title],img[alt]')){
    const m=/(\d(?:\.\d)?)\s*(?:out of 5|stars?)/i.exec(el.getAttribute('aria-label')||el.getAttribute('title')||el.getAttribute('alt')||'');
    if(m){stars=Math.round(parseFloat(m[1]));how='aria';break;}
  }
}
const isDate=t=>/^[\W_]*(?:(?:certified buyer|verified purchase)[\W_]*)?(just now|(\d+|an?)\s+(second|minute|hour|day|week|month|year)s?\s+ago|today|yesterday|[A-Za-z]{3,9}\.?\s+\d{1,2},?\s*\d{4}|[A-Za-z]{3,9}\.?,?\s*\d{4})[\W_]*$/i.test(t);
const isVer=t=>/^[\W_]*(certified buyer|verified purchase)/i.test(t);
const isNum=t=>/^\d{1,6}(\.0)?$/.test(t);
let cut=texts.findIndex(t=>isVer(t)||isDate(t)); if(cut<0) cut=texts.length;
const pre=texts.slice(0,cut);
const num=(pre.length&&/^[1-5](\.0)?$/.test(pre[0]))?pre[0]:null;
let head,nm='',city='';
const ci=pre.findIndex((t,i)=>i>0&&/^,/.test(t));
if(ci>=1){head=pre.slice(0,ci-1);nm=pre[ci-1];city=pre[ci].replace(/^,\s*/,'');}
else{const x=pre.filter(t=>!isNum(t));head=x.slice(0,-1);nm=x.length?x[x.length-1]:'';}
if(stars===null&&num) stars=parseInt(num);
const varLine=head.find(t=>/^review for\b/i.test(t));
const variant=varLine?varLine.replace(/^review for\b:?\s*/i,'').trim():'';
head=head.filter(t=>!isNum(t)&&!/^[•·|]+$/.test(t)&&!/^review for\b/i.test(t));
const title=head.length>=2?head[0]:'', body=head.length>=2?head.slice(1).join(' '):(head[0]||'');
document.querySelectorAll('[data-fk-pmore]').forEach(e=>e.removeAttribute('data-fk-pmore'));
const moreEl=[...root.querySelectorAll('span,div,a,button')].find(e=>e.children.length===0&&MORE.test(norm(e.textContent))&&shown(e));
if(moreEl) moreEl.setAttribute('data-fk-pmore','1');
const isCut=!!moreEl||/(\.\.\.|…)\s*$/.test(body);
return {found:true,match:true,stars:stars,starsHow:how,title:wf(title),body:wf(body),name:wf(nm),city:wf(city),cut:isCut,moreFound:!!moreEl,variant:wf(variant)};"""

# The live page is NEVER edited: Flipkart re-uses the same card element for another review when the list changes,
# so text written into it used to show up under the next person's name. The panel data is only remembered on
# the card here and merged into a COPY of the page when it is parsed (_HTML_JS).
_APPLY_JS = _COMMON + r"""
const id=arguments[0], rating=arguments[1], title=arguments[2], body=arguments[3];
const card=document.querySelector('[data-fk-pcard="'+id+'"]');
const ex=card&&card.querySelector('[data-fk-pex="'+id+'"]'); if(!ex) return false;
card.setAttribute('data-fk-data',JSON.stringify({id:id,rating:rating,title:title,body:body,sig:hash(norm(card.innerText))}));
card.setAttribute('data-fk-pdone',hash(cps(norm(card.innerText),160))); return true;"""

_HTML_JS = _COMMON + r"""
const use=[...document.querySelectorAll('[data-fk-data]')].filter(c=>{
  try{return JSON.parse(c.getAttribute('data-fk-data')).sig===hash(norm(c.innerText));}catch(_){return false;}});
use.forEach(c=>c.setAttribute('data-fk-use','1'));
const copy=document.documentElement.cloneNode(true);
use.forEach(c=>c.removeAttribute('data-fk-use'));
copy.querySelectorAll('[data-fk-use]').forEach(card=>{
  const d=JSON.parse(card.getAttribute('data-fk-data'));
  const ex=card.querySelector('[data-fk-pex="'+d.id+'"]'); if(!ex) return;
  const mk=(t,hide)=>{const s=document.createElement('span');s.textContent=t;s.setAttribute('data-fk-injected','1');if(hide)s.style.display='none';return s;};
  const p=ex.parentNode;
  if(d.rating) p.insertBefore(mk(String(d.rating),true),ex);
  if(d.title)  p.insertBefore(mk(d.title,false),ex);
  if(d.body)   p.insertBefore(mk(d.body,false),ex);
  ex.remove();
  card.querySelectorAll('[data-fk-pcont="'+d.id+'"]').forEach(x=>x.remove());
  [...card.querySelectorAll('span,div,a')].forEach(x=>{if(x.children.length===0&&/^(read\s+)?more$/i.test((x.textContent||'').trim()))x.remove();});
});
const full=[...document.querySelectorAll('[data-fk-full]')].map(c=>{
  try{const d=JSON.parse(c.getAttribute('data-fk-full'));return d.sig===hash(norm(c.innerText))?d:null;}catch(_){return null;}}).filter(Boolean);
full.forEach(d=>{
  const ex=copy.querySelector('[data-fk-phex="'+d.id+'"]'); if(!ex) return;
  const card=ex.closest('[data-fk-phc="'+d.id+'"]'); ex.textContent=d.body;
  if(card)[...card.querySelectorAll('span,div,a')].forEach(x=>{if(x.children.length===0&&/^(\.\.\.|\u2026)?\s*(read\s+)?more$/i.test((x.textContent||'').trim()))x.remove();});
});
return copy.outerHTML;"""

_MARK_DONE_JS = _COMMON + r"""
const card=document.querySelector('[data-fk-pcard="'+arguments[0]+'"]');
if(card) card.setAttribute('data-fk-pdone',hash(cps(norm(card.innerText),160))); return true;"""

_BACKDROP_JS = r"""
const el=document.elementFromPoint(6, Math.round(window.innerHeight/2)); if(el){el.click();return true;} return false;"""


# --------------------------------------------------------------------------------------------------------------
def _expand_more(self):
    n = 0
    try:
        n = int(self.driver.execute_script(_EXPAND_JS) or 0)       # inline 'more' links of the Overall list
    except WebDriverException:
        return 0
    if n:
        time.sleep(0.6)
    if self.settings.get("panel_enrich_cards", True):
        try:
            n += self._enrich_from_panel()
        except WebDriverException as exc:
            log.warning("panel pass interrupted: %s", str(exc)[:120])
    if self.settings.get("photo_full_text", True):
        try:
            n += self._photo_full_text()
        except WebDriverException as exc:
            log.warning("photo pass interrupted: %s", str(exc)[:120])
    if self.settings.get("expand_truncated_reviews", True) and getattr(self, "_deep_ok", True):
        try:
            n += self._expand_truncated()
        except WebDriverException as exc:
            log.debug("deep expansion interrupted: %s", str(exc)[:100])
    return n


def _photo_full_text(self):
    """Open the photo of each cut-off starred review, click 'Read more' and remember the full text."""
    from datetime import date
    from fk_parsing import parse_iso_date, parse_review_date, window_state
    start, end = (parse_iso_date(self.settings[k]) if self.settings.get(k) else None for k in ("start_date", "end_date"))
    tried = self.__dict__.setdefault("_photo_cache", {})
    done = 0
    budget_end = time.time() + float(self.settings.get("photo_round_seconds", 180))
    for c in self._js(_PHOTO_TAG_JS) or []:
        if time.time() > budget_end:
            break
        rid, vis, name = c["id"], c["vis"], c.get("name", "")
        if (start or end) and c.get("date"):
            d = parse_review_date(c["date"], date.today())
            state = window_state(d["earliest"], d["latest"], start, end)
            if state in ("before", "after") or (state == "uncertain" and not self.settings.get("include_uncertain_dates", True)):
                continue
        full = tried.get(c["key"])
        if full is None:
            full = ""
            for i in range(int(self._js(_MEDIA_JS, rid) or 0)):
                url_before = self.url
                if not self._click_css('[data-fk-media="%s-%d"]' % (rid, i)):
                    continue
                end_at = time.time() + max(float(self.settings.get("photo_wait_seconds", 12)), 4.0)
                time.sleep(float(self.settings.get("photo_settle_seconds", 2)))   # let the viewer finish opening
                clicked_more = False
                while time.time() < end_at and not full:
                    time.sleep(0.4)
                    full = self._js(_PHOTO_READ_JS, rid, vis, name) or ""
                    if not full and not clicked_more:
                        info = self._js(fk_browser._FIND_READMORE_JS.replace("data-fk-card", "data-fk-phc"), rid, vis[:30]) or {}
                        if info.get("found"):
                            clicked_more = self._click_css('[data-fk-readmore="1"]', info.get("dx", 0), info.get("dy", 0))
                if full:                            # keep the photo open, then read it AGAIN before closing
                    time.sleep(float(self.settings.get("photo_view_seconds", 4)))
                    again = self._js(_PHOTO_READ_JS, rid, vis, name) or ""
                    if len(again) > len(full):
                        full = again
                self._pf_close_viewer(url_before)
                if full and self._js(_PHOTO_READ_JS, rid, vis, name):      # viewer did not close: reload the list
                    log.warning("photo viewer stayed open; reloading the reviews page")
                    self.reload_reviews()
                if full:
                    break
            tried[c["key"]] = full
            if not full:
                log.info("photo viewer gave no full text for %s", name or "a review")
                self._snapshot_once("photo_not_read")
        self._js(_PHOTO_STORE_JS, rid, full)
        done += 1 if full else 0
    if done:
        log.info("photo viewer: %d cut-off review(s) completed", done)
    return done


def _pf_close_viewer(self, url_before):
    if self.url == url_before:
        self._press_escape()
        time.sleep(0.5)
        # still covering the page -> use its close / back button
        covered = self._js("const e=document.elementFromPoint(6,innerHeight/2);"
                           "for(let n=e;n&&n.nodeType===1;n=n.parentElement){if(getComputedStyle(n).position==='fixed')return true;}return false;")
        if covered:
            self._js(_CLOSE_OVERLAY_JS)
            time.sleep(0.5)
    if self.url != url_before:
        try:
            self.driver.back()
            time.sleep(1.5)
        except WebDriverException:
            pass
    self._pf_ensure_reviews_page()


def _pf_panel_open(self):
    try:
        return bool(self._js(_PANEL_OPEN_JS))
    except WebDriverException:
        return False


def _pf_click(self, rid, attempt):
    if attempt == 0:
        if self._click_css('[data-fk-pex="%s"]' % rid):
            return True
    try:
        return bool(self._js(_CLICK_JS, rid, 1 if attempt == 1 else 2))
    except WebDriverException:
        return False


def _pf_ensure_reviews_page(self):
    """Never end up on the browser start page / a non-reviews page (driver.back() once too often)."""
    u = self.url or ""
    if "flipkart.com" in u and "product-reviews" in u:
        return True
    log.warning("left the reviews page (now: %s); trying to return", u[:80])
    try:
        self.driver.forward()
        time.sleep(1.5)
    except WebDriverException:
        pass
    u = self.url or ""
    if "product-reviews" in u:
        return True
    return bool(self.reload_reviews())


def _pf_close(self, url_before):
    """Close the panel and VERIFY it is gone before the next card is touched."""
    for step in range(5):
        if not self._pf_panel_open():
            break
        try:
            if step == 0:
                self._press_escape()
            elif step == 1:
                self._js(_CLOSE_OVERLAY_JS)
            elif step == 2:
                self._js(_BACKDROP_JS)
            elif step == 3:
                self._press_escape()
                self._press_escape()
            else:
                self.driver.back()                       # last resort only
        except WebDriverException:
            pass
        time.sleep(0.5)
    self._pf_ensure_reviews_page()
    return not self._pf_panel_open()


def _pf_open_read(self, c):
    rid, prefix, name = c["id"], c["prefix"], c.get("name", "")
    wait = max(float(self.settings.get("panel_wait_seconds", 6)), 4.0)
    url_before = self.url
    for attempt in range(3):
        if self._pf_panel_open():                                   # a leftover panel would show the wrong review
            self._pf_close(url_before)
        if not self._pf_click(rid, attempt):
            continue
        data, end = None, time.time() + wait
        while time.time() < end:
            r = self._js(_READ_JS, rid, prefix, name) or {}
            if r.get("found") and r.get("match"):
                data = r
                break
            time.sleep(0.3)
        if data and data.get("stars") is None:                      # stars are canvases: wait until painted
            end2 = time.time() + 2.5
            while time.time() < end2:
                time.sleep(0.3)
                r2 = self._js(_READ_JS, rid, prefix, name) or {}
                if r2.get("found") and r2.get("match") and r2.get("stars") is not None:
                    data = r2
                    break
        if data and data.get("moreFound") and self._click_css('[data-fk-pmore="1"]'):
            n0, end3 = len(data.get("body", "")), time.time() + 3.0
            while time.time() < end3:
                time.sleep(0.4)
                r3 = self._js(_READ_JS, rid, prefix, name) or {}
                if r3.get("found") and r3.get("match") and (len(r3.get("body", "")) > n0 or not r3.get("moreFound")):
                    data = r3
                    data["expanded_in_panel"] = True
                    break
        if data:                                    # keep the panel open, then read it AGAIN before closing
            time.sleep(float(self.settings.get("panel_view_seconds", 4)))
            last = self._js(_READ_JS, rid, prefix, name) or {}
            if (last.get("found") and last.get("match") and len(last.get("body", "")) >= len(data.get("body", ""))):
                if last.get("stars") is None:
                    last["stars"] = data.get("stars")
                data = dict(data, **last)
        if not data and "panel_open_unreadable" not in self._snapped:
            self._snapshot_once("panel_open_unreadable")           # taken WITH the panel open: send me this one
            log.info("panel unreadable for excerpt %r; attempt %d", prefix, attempt + 1)
        self._pf_close(url_before)
        if data and (data.get("body") or data.get("title")):
            return data
    return None


def _enrich_from_panel(self):
    limit = int(self.settings.get("panel_max_per_round", 60))
    budget_end = time.time() + float(self.settings.get("panel_round_seconds", 900))
    attempted, done = set(), 0
    for _batch in range(80):
        if time.time() > budget_end:
            log.warning("panel pass: time budget used up; remaining cards are retried next round")
            break
        cards = [c for c in (self._js(_TAG_JS, limit, bool(self.settings.get("panel_all_cards", False))) or [])
                 if c["key"] not in attempted]
        if not cards:
            break
        for c in cards:
            if time.time() > budget_end:
                break
            key, rid = c["key"], c["id"]
            attempted.add(key)
            data = self._panel_cache.get(key)
            if data is None:
                try:
                    data = self._pf_open_read(c)
                except WebDriverException as exc:
                    log.debug("panel card %s interrupted: %s", rid, str(exc)[:100])
                    data = None
                    self._pf_ensure_reviews_page()
                if data:
                    self._panel_cache[key] = data
            try:
                if data:
                    body = data.get("body", "")
                    if data.get("cut") and not re.search(r"(\.\.\.|…)\s*$", body):
                        body += "…"
                    self._panel_records[key] = {
                        "User Name": data.get("name") or c.get("name", ""),
                        "Location": data.get("city", ""),
                        "Ratings": data.get("stars"),
                        "Short Review": data.get("title") or "N/A",
                        "Review Description": body or "N/A",
                        "Truncated": bool(data.get("cut")),
                        "prefix": c["prefix"],
                    }
                    self._js(_APPLY_JS, rid, data.get("stars"), data.get("title", ""), body)
                    with _EXPAND_LOCK:
                        PANEL_STATS["read"] += 1
                        PANEL_STATS["cut"] += 1 if data.get("cut") else 0
                        PANEL_STATS["expanded"] += 1 if data.get("expanded_in_panel") else 0
                        if data.get("stars") is None:
                            PANEL_STATS["no_stars"] += 1
                    done += 1
                else:
                    self._panel_fails[key] = self._panel_fails.get(key, 0) + 1
                    with _EXPAND_LOCK:
                        PANEL_STATS["failed"] += 1
                    log.info("review card %s: panel could not be read (excerpt %r)", rid, c["prefix"])
                    if self._panel_fails[key] >= 2:
                        self._js(_MARK_DONE_JS, rid)               # give up on this one, N/A is genuine
            except WebDriverException as exc:
                log.debug("panel card %s write-back failed: %s", rid, str(exc)[:100])
    if done:
        log.info("panel pass: %d cards read (totals: read %d, failed %d, no stars %d)",
                 done, PANEL_STATS["read"], PANEL_STATS["failed"], PANEL_STATS["no_stars"])
    return done


def _pf_html(self):
    try:
        return self.driver.execute_script(_HTML_JS)
    except WebDriverException:
        return self.driver.page_source


LivePage.html = _pf_html
LivePage._photo_full_text = _photo_full_text
LivePage._pf_close_viewer = _pf_close_viewer
LivePage.expand_more = _expand_more
LivePage._enrich_from_panel = _enrich_from_panel
LivePage._pf_open_read = _pf_open_read
LivePage._pf_close = _pf_close
LivePage._pf_click = _pf_click
LivePage._pf_panel_open = _pf_panel_open
LivePage._pf_ensure_reviews_page = _pf_ensure_reviews_page
LivePage._close_overlay = lambda self, rid, prefix, url_before: self._pf_close(url_before)