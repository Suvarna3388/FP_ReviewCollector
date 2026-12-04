# fk_match_fix.py -- fixes WRONG review text / WRONG "Source Sections" (seen especially with parallel browsers).
#
# HOW TO USE: put next to fk_collect.py and add these two lines at the very END of fk_collect.py
# (match fix first, then the cut-review fix):
#         import fk_match_fix  # noqa
#         import fk_cut_fix    # noqa
#
# Root causes found in the code, and what this file changes
# ---------------------------------------------------------
# 1. WRONG TEXT / WRONG SECTIONS.  fk_collect._names_match treated ANY shorter name as "a cut name":
#    'Rajesh' == 'Rajesh Barman', 'Amit' == 'Amit Kumar'.  _same_review then also accepted "same name + same city +
#    same Date" without comparing the text, and a relative date ('4 days ago') becomes the SAME absolute day for
#    everybody.  Two different people were therefore merged: one got the other's review text and sections.
#    -> a name only matches a shorter one when the shorter one really ends in '...' / '…' (Flipkart's own cut-off
#       marker, e.g. 'SUJAN KUMA…'); short texts need the same Date to match; short GENERIC names need more text.
# 2. A duplicate could overwrite a complete review.  -> a duplicate may only complete a CUT text, and only with a
#    text that continues it (same beginning).  Same guard when panel data is written back to a review.
# 3. A section click that silently did nothing (4 busy browsers = slow page) kept the OLD list, which was then
#    labelled with the NEW topic name.  -> after a topic click the list must really have changed (or the chip must
#    look selected); otherwise the click counts as failed and fk_collect's existing retry/reset logic runs.
# 4. The panel text was written back into the card by a number; when Flipkart re-used that page element for a
#    different review the text landed in the wrong review.  -> the card's content is checked first.
import logging
import re
import time

import fk_collect as fk

log = logging.getLogger("fk")
_ELL_END = re.compile(r"(\u2026|\.\.\.)\s*$")
MIN_OVERLAP = 25          # characters of shared text that identify a review on their own
MIN_OVERLAP_SAME_DATE = 10


# --------------------------------------------------------------------------- identity of a review
def _names_match(a, b):
    ra, rb = str(a.get("User Name") or ""), str(b.get("User Name") or "")
    fa, fb = fk._flat(ra), fk._flat(rb)
    if not fa or not fb:
        return False
    if fa == fb:
        return True
    (rs, fs), (_rl, fl) = sorted(((ra, fa), (rb, fb)), key=lambda x: len(x[1]))
    # the shorter name may only be a prefix of the longer one when IT carries Flipkart's cut-off marker
    return len(fs) >= 4 and fl.startswith(fs) and bool(_ELL_END.search(rs))


def _same_review(a, b):
    if not (fk._names_match(a, b) and fk._cities_match(a, b)):
        return False
    ta, tb = fk._text_of(a), fk._text_of(b)
    short, long_ = sorted((ta, tb), key=len)
    da, db = a.get("Date"), b.get("Date")
    same_date = da == db and da not in (None, "", "N/A")
    if len(short) >= MIN_OVERLAP and short in long_:
        return True
    if len(short) >= MIN_OVERLAP_SAME_DATE and short in long_ and same_date:
        return True
    generic = fk._flat(a.get("User Name")) in fk.GENERIC_NAMES or fk._flat(b.get("User Name")) in fk.GENERIC_NAMES
    # excerpt taken from the middle of a long review: no text overlap, so a REAL name + city + date decides
    return (not generic) and same_date and fk._flat(a.get("User Name")) == fk._flat(b.get("User Name"))


def _continues(new_text, old_text):
    """new_text is a longer version of old_text (same beginning)."""
    new, old = fk._flat(new_text), fk._flat(old_text)
    return len(new) > len(old) and new.startswith(old[:20])


def _dedupe_rated(rated, sec, stats):
    unique = []
    for r in rated:
        host = next((x for x in unique if x.get("Ratings") == r.get("Ratings") and fk._same_review(r, x)), None)
        if host is None:
            unique.append(r)
            continue
        sec[id(host)] |= sec[id(r)]
        stats["rated_duplicates_merged"] += 1
        if not fk._has_real_variant(host) and fk._has_real_variant(r):
            host["Variant"] = r["Variant"]
        # only a CUT text may take text from its duplicate, and only text that continues it
        if (fk._is_cut(host.get("Review Description"), host.get("Truncated"))
                and not fk._is_cut(r.get("Review Description"), r.get("Truncated"))
                and _continues(r.get("Review Description"), host.get("Review Description"))):
            for k in ("Short Review", "Review Description", "Truncated"):
                host[k] = r[k]
    return unique


def _apply_panel_records(page, reviews):
    """Same as fk_collect._apply_panel_records, plus: a card that already has its own text only accepts panel
    text that continues it (so a wrongly matched panel can never replace another person's review)."""
    getter = getattr(page, "panel_records", None)
    records = getter() if callable(getter) else []
    if not records:
        return 0
    n = 0
    for r in reviews:
        p = next((x for x in records if fk._panel_match(r, x)), None)
        if p is None:
            continue
        was_rated = fk._is_rated(r)
        if not was_rated and isinstance(p.get("Ratings"), int):
            r["Ratings"] = p["Ratings"]
        new, cur = p.get("Review Description"), r.get("Review Description")
        if not was_rated:
            r["Short Review"], r["Review Description"] = p["Short Review"], new
            r["Truncated"] = p["Truncated"]
        else:
            if not fk._blank(p["Short Review"]) and fk._blank(r.get("Short Review")):
                r["Short Review"] = p["Short Review"]
            if not fk._blank(new) and (fk._blank(cur) or _continues(new, cur)):
                r["Review Description"], r["Truncated"] = new, p["Truncated"]
        n += 1
    return n


fk._names_match = _names_match
fk._same_review = _same_review
fk._dedupe_rated = _dedupe_rated
fk._apply_panel_records = _apply_panel_records

# --------------------------------------------------------------------------- browser side (needs Selenium module)
_CHIP_SELECTED_JS = r"""
const norm=t=>(t||'').replace(/\s+/g,' ').trim();
const label=arguments[0], group=arguments[1]||[], need=Math.min(3,group.length);
const shown=e=>!!(e.offsetWidth||e.offsetHeight||e.getClientRects().length);
const cands=[...document.querySelectorAll('button,[role=button],a,div,span')]
  .filter(e=>e.children.length===0&&norm(e.textContent)===label&&shown(e));
for(const c of cands){
  let node=c;
  for(let i=0;i<5&&node&&node.parentElement;i++){
    node=node.parentElement;
    const kids=[...node.children], texts=kids.map(k=>norm(k.innerText||k.textContent));
    if(texts.includes(label)&&group.filter(g=>texts.includes(g)).length>=need){
      if(kids.length<3) return null;
      const sig=k=>{const leaf=[...k.querySelectorAll('*')].find(e=>e.children.length===0&&norm(e.textContent))||k;
        const a=getComputedStyle(k), b=getComputedStyle(leaf);
        return [a.backgroundColor,a.borderTopColor,a.borderTopWidth,b.color,b.fontWeight].join('|');};
      const sigs=kids.map(sig), count={};
      sigs.forEach(s=>count[s]=(count[s]||0)+1);
      const keys=Object.keys(count); if(keys.length!==2) return null;
      const lone=keys.find(k=>count[k]===1); if(lone===undefined) return null;
      return sigs[texts.indexOf(label)]===lone;     // the one chip that looks different = the selected one
    }
  }
}
return null;"""


def _patch_browser():
    import fk_browser
    import fk_panel_fix
    Live = fk_browser.LivePage
    if getattr(Live, "_fk_match_fix", False):
        return

    def _chip_selected(self, label, group):
        try:
            return self.driver.execute_script(_CHIP_SELECTED_JS, label, list(group))
        except Exception:
            return None

    orig_topic, orig_sort, orig_reload = Live.select_topic, Live.select_sort_order, Live.reload_reviews

    def reload_reviews(self):
        self._active_topic = None                    # None = the default list (first chip)
        return orig_reload(self)

    def select_topic(self, label):
        prev = getattr(self, "_active_topic", None)
        before = self._list_signature()
        if not orig_topic(self, label):
            self._active_topic = "?"
            return False
        if prev is None:
            tops = self.list_topics()
            prev = tops[0] if tops else "?"
        if prev == label:
            self._active_topic = label
            return True

        def verified():
            if self._list_signature() != before:
                return True
            return self._chip_selected(label, self.list_topics()) is True

        if not verified():                           # the click did nothing yet: click once more, then judge
            self._click_chip(label, self.list_topics(), strict=True)
            if not verified():
                self._active_topic = "?"
                log.warning("topic '%s': the list did not change after the click; treated as failed (retry follows)", label)
                self._snapshot_once(f"topic_{label}_unchanged")
                return False
        self._active_topic = label
        return True

    def select_sort_order(self, sort_order):
        before = self._list_signature()
        if not orig_sort(self, sort_order):
            return False
        label = fk_browser._SORT_LABELS.get(str(sort_order).strip().upper())
        if label and self._list_signature() == before and self._chip_selected(label, fk_browser._SORT_GROUP) is False:
            log.warning("sort '%s': chip does not look selected and the list did not change; treated as failed", label)
            self.last_page_navigation = {"status": "sort_not_selectable", "review_blocks": 0}
            return False
        return True

    Live._chip_selected, Live.reload_reviews = _chip_selected, reload_reviews
    Live.select_topic, Live.select_sort_order = select_topic, select_sort_order

    # panel text may only be written into the card it was read for
    tag = fk_panel_fix._TAG_JS
    anchor = "const key=cps(norm(card.innerText),160);"
    if anchor in tag:
        fk_panel_fix._TAG_JS = tag.replace(anchor, anchor + "\n  card.setAttribute('data-fk-pkey',key);", 1)
    app = fk_panel_fix._APPLY_JS
    anchor2 = "if(!ex) return false;"
    if anchor2 in app and "data-fk-pkey" not in app:
        fk_panel_fix._APPLY_JS = app.replace(
            anchor2, anchor2 + "\nconst want=card.getAttribute('data-fk-pkey');"
            "\nif(want && cps(norm(card.innerText),160)!==want) return false;", 1)
    Live._fk_match_fix = True


try:
    _patch_browser()
except Exception as exc:       # e.g. offline tests without Selenium: the matching fixes above still apply
    log.warning("fk_match_fix: browser part not applied (%s)", str(exc)[:120])