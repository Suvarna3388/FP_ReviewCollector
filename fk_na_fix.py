# fk_na_fix.py  -- ADDITIVE fix: one last check of every N/A before the report is written.
#
# HOW TO USE (nothing else in your code changes):
#     put this file next to fk_collect.py; fk_collect.py already ends with
#         import fk_na_fix  # noqa  (wraps collect_all_sections, after fk_cut_fix)
#
# Why it is needed
# ----------------
# When a review card or its 'Complete Review' panel could not be read in time, the record keeps N/A in
# rating / user name / short review / description / variant. Nothing looked at those records again.
#
# What this does (runs ONCE, after the cut-off fix, before the report is built):
#   1. finds every review that still has N/A in Ratings, User Name, Short Review, Review Description or Variant;
#   2. looks up the lists that showed it (the 'Source Sections' value, Overall included) and reopens them;
#   3. finds THAT review's card (name + city + text must agree), opens its 'Complete Review' panel and reads it;
#   4. accepts the panel only if it is verifiably the same review (name / city / text anchors, no conflicts);
#   5. replaces ONLY the N/A fields with what Flipkart shows. A value that was already read is never changed.
#      A field that is still empty after a verified read is genuinely empty on Flipkart (e.g. photo-only review).
# Any error inside this step is caught: the original result is returned unchanged.
# Optional fk_config.json settings (defaults in brackets):
#   fix_na_fields [true]        na_fix_seconds [900]       na_fix_max_lists [10]
#   na_fix_retries [1]          na_fix_scan_limit [400]    na_fix_max_rounds [60]
#   na_fix_variant [false]  (true: also reopen reviews only because their Variant is N/A - slow, rarely useful)
#   (uses your existing parallel_workers: helper Chromes read different lists at the same time)
import logging
import queue
import re
import threading
import time
from collections import Counter

import fk_collect as fk

log = logging.getLogger("fk")

FIELDS = ("Ratings", "User Name", "Short Review", "Review Description", "Variant")
_IMPORTANT = ("Ratings", "User Name", "Short Review")      # gaps worth a second try when the panel was unreadable
_SORT_BY_LABEL = {v: k for k, v in fk.SORT_LABELS.items()}
_NEEDED = ("_pf_open_read", "select_topic", "select_sort_order", "reload_reviews",
           "scroll_down", "wait_for_change", "date_count", "_js")
_ELL = re.compile(r"(\.\.\.|…)\s*$")


# ---- what is missing ---------------------------------------------------------------------------------
def _blank(v):
    return str(v if v is not None else "").strip() in ("", "N/A")


_CHECK_VARIANT = False       # set from fk_config.json 'na_fix_variant' when the pass starts


def _gaps(r):
    """Fields still N/A. 'Variant' only counts when na_fix_variant is true: most Flipkart reviews have NO variant,
    so reopening hundreds of reviews just for it wastes minutes (the value is still filled whenever a review
    is opened for another reason)."""
    out = []
    if not isinstance(r.get("Ratings"), int):
        out.append("Ratings")
    out += [f for f in FIELDS[1:] if (f != "Variant" or _CHECK_VARIANT) and _blank(r.get(f))]
    return out


def _lists_of(r):
    """'Bass: Latest, Most Helpful | Overall: Latest' -> [('Bass','MOST_RECENT'), ..., ('Overall','MOST_RECENT')]."""
    out = []
    for part in str(r.get("Source Sections") or "").split(" | "):
        topic, _, sorts = part.partition(": ")
        topic = topic.strip()
        if not topic:
            continue
        for s in sorts.split(","):
            key = _SORT_BY_LABEL.get(s.strip())
            if key and (topic, key) not in out:
                out.append((topic, key))
    return out


def _locatable(r):
    """Can the review be found again? It needs a real name or some text; a record with neither cannot be located."""
    return bool(fk._flat(r.get("User Name")) or fk._text_of(r))


# ---- finding the right card, then proving the panel is that review --------------------------------------
def _card_matches(c, r, dup):
    cname, rname = fk._flat(c.get("name")), fk._flat(r.get("User Name"))
    key = fk._flat(c.get("key"))
    city = fk._flat(r.get("Location"))
    if city and city not in key:
        return False
    pre, txt = fk._flat(c.get("prefix"))[:18], fk._text_of(r)
    body18 = fk._flat(r.get("Review Description"))[:18]
    in_text = bool(txt) and ((len(pre) >= 8 and pre in txt) or (len(body18) >= 8 and body18 in key))
    if not rname:                                   # no name on record: the text has to identify it
        return in_text
    if not fk._names_match({"User Name": cname}, r):
        return False
    if rname in fk.GENERIC_NAMES:                   # 'Flipkart Customer' is not unique
        if in_text:
            return True
        return bool(not txt and city and city in key and dup[(rname, city)] == 1)
    if not txt and dup[(rname, city)] > 1:          # same reviewer, several reviews, no text to tell them apart
        return False
    return True


def _verify(r, d):
    """The panel `d` must be THIS review: no conflicting field and at least one positive anchor."""
    rn, pn = fk._flat(r.get("User Name")), fk._flat(d.get("name"))
    generic = rn in fk.GENERIC_NAMES
    anchors = 0
    if rn and pn:
        if not fk._names_match({"User Name": d.get("name")}, r):
            return False
        anchors += 0 if generic else 1
    rc, pc = fk._flat(r.get("Location")), fk._flat(d.get("city"))
    if rc and pc:
        if rc != pc:
            return False
        anchors += 1 if generic else 0
    body, desc = fk._flat(d.get("body")), fk._flat(r.get("Review Description"))
    if body and desc:
        a, b = sorted((body, desc), key=len)
        if not (b.startswith(a[:20]) or a in b):
            return False
        anchors += 1
    title, short = fk._flat(d.get("title")), fk._flat(r.get("Short Review"))
    if title and short:
        if not (title == short or title in short or short in title):
            return False
        anchors += 1
    return anchors >= 1


def _fill(r, d):
    """Fill ONLY the N/A fields. Returns the list of fields that were filled."""
    done = []
    stars = d.get("stars")
    if not isinstance(r.get("Ratings"), int) and isinstance(stars, int) and 1 <= stars <= 5:
        r["Ratings"] = stars
        done.append("Ratings")
    name = str(d.get("name") or "").strip()
    if _blank(r.get("User Name")) and name:
        r["User Name"] = name
        done.append("User Name")
    if _blank(r.get("Location")) and d.get("city"):
        r["Location"] = d["city"]
    title = str(d.get("title") or "").strip()
    if _blank(r.get("Short Review")) and title:
        r["Short Review"] = title
        done.append("Short Review")
    body = str(d.get("body") or "").strip()
    if _blank(r.get("Review Description")) and body and fk._flat(body) != fk._flat(r.get("Short Review")):
        if d.get("cut") and not _ELL.search(body):
            body += "…"
        r["Review Description"] = body
        r["Truncated"] = bool(d.get("cut"))
        r["Full Text Source"] = "N/A re-check (Complete Review panel)"
        done.append("Review Description")
    variant = str(d.get("variant") or "").strip()
    if _blank(r.get("Variant")) and variant:
        r["Variant"] = variant
        done.append("Variant")
    return done


# ---- reading one list ------------------------------------------------------------------------------------
def _scan_list(page, todo, settings, deadline, fp, dup, stats, lock):
    """Scroll the open list; open the panel of cards that match a pending review. Returns reviews that were read."""
    limit = int(settings.get("na_fix_scan_limit", 400))
    max_rounds = int(settings.get("na_fix_max_rounds", 60))
    patience = int(fk._cfg(settings, "scroll_patience"))
    tried, read, stagnant, rounds, recoveries = set(), [], 0, 0, 0
    todo = list(todo)
    while todo and rounds < max_rounds and not fk._expired(deadline):
        for c in (page._js(fp._TAG_JS, limit, True) or []):      # True: also cards that already show stars
            if not todo or fk._expired(deadline):
                break
            if c["key"] in tried:
                continue
            cands = [r for r in todo if _card_matches(c, r, dup)]
            if not cands:
                continue
            tried.add(c["key"])
            data = page._pf_open_read(c)
            if data:
                for host in cands:
                    if _verify(host, data):
                        filled = _fill(host, data)
                        with lock:
                            for f in filled:
                                stats["filled"][f] += 1
                        read.append(host)
                        todo.remove(host)
                        break
            try:
                page._js(fp._MARK_DONE_JS, c["id"])
            except Exception:
                pass
        if not todo:
            break
        before = page.date_count()
        page.scroll_down()
        page.wait_for_change(before, fk._cfg(settings, "scroll_wait_seconds"))
        rounds += 1
        stagnant = 0 if page.date_count() > before else stagnant + 1
        if stagnant >= patience:
            more = getattr(page, "has_more", None)
            if recoveries < 2 and callable(more) and more():
                recoveries += 1
                try:
                    page.nudge_scroll()
                except Exception:
                    pass
                stagnant = max(0, stagnant - 1)
                continue
            break
    return read


def _read_group(pg, state, t, sort, todo, settings, deadline, fp, dup, stats, lock):
    """Open list t/sort on browser `pg`; returns (reviews read, list visited). Never raises."""
    try:
        ok = True if state["topic"] == t else bool(pg.select_topic(t))
        if not ok:
            pg.reload_reviews()
            ok = bool(pg.select_topic(t))
        state["topic"] = t if ok else None
        if not ok or not pg.select_sort_order(sort):
            return [], False
        return _scan_list(pg, todo, settings, deadline, fp, dup, stats, lock), True
    except Exception as exc:
        state["topic"] = None
        log.warning("na-fix: list %s / %s skipped: %s", t, sort, str(exc)[:100])
        return [], False


def _assign(pending, plan, attempts, retries):
    """Give every pending review to ONE list: the one it was tried in least. Parallel browsers never repeat work."""
    groups = {}
    for r in pending:
        important = any(g in _IMPORTANT for g in _gaps(r))
        cap = 1 + (retries if important else 0)
        mine = [l for l in plan if l in _lists_of(r) and attempts[(id(r), l)] < cap]
        if not mine:
            continue
        lst = min(mine, key=lambda l: attempts[(id(r), l)])
        attempts[(id(r), lst)] += 1
        groups.setdefault(lst, []).append(r)
    return [(t, so, todo) for (t, so), todo in groups.items()]


# ---- the pass --------------------------------------------------------------------------------------------
def fix_na_fields(page, settings, reviews, info):
    if not settings.get("fix_na_fields", True):
        return reviews
    global _CHECK_VARIANT
    _CHECK_VARIANT = bool(settings.get("na_fix_variant", False))
    targets = [r for r in reviews if _gaps(r)]
    by_field = Counter(g for r in targets for g in _gaps(r))
    stats = {"records_with_na": len(targets), "na_before": dict(by_field), "filled": Counter(),
             "records_read": 0, "not_locatable": 0, "lists_visited": 0, "browsers": 1}
    info["na_fix"] = stats
    if not targets:
        return reviews
    pending = [r for r in targets if _locatable(r) and _lists_of(r)]
    stats["not_locatable"] = len(targets) - len(pending)
    import fk_browser  # noqa: F401  (loads fk_panel_fix through its last line)
    import fk_panel_fix as fp
    if not all(callable(getattr(page, n, None)) for n in _NEEDED):
        log.info("na-fix: this page object cannot open reviews again; %d review(s) with N/A left as they are",
                 len(targets))
        return reviews
    dup = Counter((fk._flat(r.get("User Name")), fk._flat(r.get("Location"))) for r in reviews)
    plan = []
    for r in pending:
        for lst in _lists_of(r):
            if lst not in plan:
                plan.append(lst)
    plan.sort(key=lambda l: (l[0] == "Overall", -sum(1 for r in pending if l in _lists_of(r))))   # Overall last
    plan = plan[:int(settings.get("na_fix_max_lists", 10))]
    own = time.time() + float(settings.get("na_fix_seconds", 900))
    deadline = min(settings.get("deadline_epoch") or own, own)
    retries = int(settings.get("na_fix_retries", 1))
    log.info("na-fix: %d review(s) have N/A (%s); %d can be looked up again; %d candidate list(s)",
             len(targets), ", ".join(f"{k}: {v}" for k, v in by_field.items()), len(pending), len(plan))
    try:
        page.reload_reviews()
    except Exception:
        pass

    workers = max(1, int(settings.get("parallel_workers", 1)))
    lock = threading.Lock()
    states = {id(page): {"topic": None}}
    clones, attempts, first_round = [], Counter(), True
    read_ids = set()
    try:
        while pending and not fk._expired(deadline):
            groups = _assign(pending, plan, attempts, retries)
            if not groups:
                break
            if first_round and workers > 1 and len(groups) > 1 and callable(getattr(page, "clone", None)):
                def make(n):
                    try:
                        pg = page.clone()
                        with lock:
                            clones.append(pg)
                            states[id(pg)] = {"topic": None}
                    except Exception as exc:
                        log.warning("na-fix: helper browser %d unavailable (%s)", n, str(exc)[:100])
                makers = [threading.Thread(target=make, args=(n,), daemon=True)
                          for n in range(1, min(workers, len(groups)))]
                for m in makers:
                    m.start()
                for m in makers:
                    m.join()
                stats["browsers"] = 1 + len(clones)
            first_round = False
            q = queue.Queue()
            for g in groups:
                q.put(g)

            def work(pg):
                while True:
                    try:
                        t, so, todo = q.get_nowait()
                    except queue.Empty:
                        return
                    if fk._expired(deadline):
                        return
                    log.info("na-fix: list %s / %s (%d review(s) to re-check)", t, so, len(todo))
                    done, visited = _read_group(pg, states[id(pg)], t, so, todo, settings, deadline, fp,
                                                dup, stats, lock)
                    with lock:
                        stats["lists_visited"] += 1 if visited else 0
                        for host in done:
                            if id(host) not in read_ids:
                                read_ids.add(id(host))
                                stats["records_read"] += 1
                            if host in pending:
                                pending.remove(host)       # verified panel read: its remaining N/A is genuine

            threads = [threading.Thread(target=work, args=(pg,), daemon=True) for pg in clones]
            for th in threads:
                th.start()
            work(page)
            for th in threads:
                th.join()
    finally:
        for pg in clones:
            try:
                pg.close()
            except Exception:
                pass
    stats["filled"] = dict(stats["filled"])
    left = Counter(g for r in reviews for g in _gaps(r))
    stats["na_after"] = dict(left)
    log.info("na-fix: %d review(s) re-read, N/A filled %s; lists visited %d; browsers %d",
             stats["records_read"], stats["filled"] or "none", stats["lists_visited"], stats["browsers"])
    log.info("na-fix: N/A still in the report (nothing more shown by Flipkart, or review could not be opened): %s",
             dict(left) or "none")
    return reviews


_orig = fk.collect_all_sections


def collect_all_sections(page, selectors, settings, base_url=None, window=None, today=None):
    reviews, info = _orig(page, selectors, settings, base_url, window, today)
    try:
        reviews = fix_na_fields(page, settings, reviews, info)
    except Exception as exc:                       # never lose the normal result because of this extra step
        log.warning("na-fix skipped: %s", str(exc)[:150])
    return reviews, info


collect_all_sections.__doc__ = _orig.__doc__
fk.collect_all_sections = collect_all_sections
