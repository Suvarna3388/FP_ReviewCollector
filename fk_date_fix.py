# fk_date_fix.py -- stop opening 'Complete Review' panels for reviews OUTSIDE the requested date range.
#
# HOW TO USE: put next to fk_collect.py and add this line at the end of fk_collect.py, AFTER fk_match_fix:
#         import fk_match_fix  # noqa
#         import fk_date_fix   # noqa
#         import fk_cut_fix    # noqa
#
# Why it happened: the panel pass (fk_panel_fix._enrich_from_panel) runs after EVERY scroll round and clicks EVERY
# card on the page. The date range is only applied later, when the finished list is filtered. So old reviews were
# opened (and the date of each card was never looked at).
# What this does: the card scan now also reports the date text shown on the card. Cards whose date is entirely
# before start_date or after end_date (and, when include_uncertain_dates is false, cards whose date cannot be
# proven inside the range) are marked done WITHOUT being clicked. No date range given -> nothing changes.
# Scrolling is unchanged; only the clicking is limited. Cards without a readable date are still opened (safe).
import logging
import re
from datetime import date

from fk_parsing import parse_iso_date, parse_review_date, window_state

log = logging.getLogger("fk")

_DATE_JS = r"""
const DLEAF=/^[\W_]*(?:(?:certified buyer|verified purchase)[\W_]*)?(just now|(?:\d+|an?)\s+(?:second|minute|hour|day|week|month|year)s?\s+ago|today|yesterday|[A-Za-z]{3,9}\.?\s+\d{1,2},?\s*\d{4}|[A-Za-z]{3,9}\.?,?\s*\d{4})[\W_]*$/i;
  let dt=''; for(let k=tx.length-1;k>=0;k--){const m=DLEAF.exec(tx[k]); if(m){dt=m[1];break;}}
  out.push({id:id,prefix:cps(pf,30),name:wf(nm),key:key,date:dt});"""


def _window(settings):
    def one(k):
        v = settings.get(k)
        try:
            return parse_iso_date(v) if v else None
        except ValueError:
            return None
    return one("start_date"), one("end_date")


def _patch():
    import fk_browser
    import fk_panel_fix as fp
    Live = fk_browser.LivePage
    if getattr(Live, "_fk_date_fix", False):
        return
    anchor = "out.push({id:id,prefix:cps(pf,30),name:wf(nm),key:key});"
    if anchor not in fp._TAG_JS:
        log.warning("fk_date_fix: card scan script not recognised; date limit NOT applied")
        return
    fp._TAG_JS = fp._TAG_JS.replace(anchor, _DATE_JS, 1)
    orig_js = Live._js

    def _js(self, script, *args):
        res = orig_js(self, script, *args)
        if script is not fp._TAG_JS or not isinstance(res, list):
            return res
        start, end = _window(self.settings)
        if not (start or end):
            return res
        keep_uncertain = bool(self.settings.get("include_uncertain_dates", True))
        today, kept = date.today(), []
        for c in res:
            raw = c.get("date") or ""
            d = parse_review_date(raw, today) if raw else None
            state = window_state(d["earliest"], d["latest"], start, end) if d else "undated"
            if state in ("before", "after") or (state == "uncertain" and not keep_uncertain):
                try:
                    orig_js(self, fp._MARK_DONE_JS, c["id"])           # never clicked, never offered again
                except Exception:
                    pass
                self._date_skipped = getattr(self, "_date_skipped", 0) + 1
                continue
            kept.append(c)
        return kept

    Live._js = _js
    Live._fk_date_fix = True


try:
    _patch()
except Exception as exc:
    log.warning("fk_date_fix not applied: %s", str(exc)[:120])