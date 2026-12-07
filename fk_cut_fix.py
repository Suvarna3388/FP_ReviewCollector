# fk_cut_fix.py  -- ADDITIVE fix: finish review texts that are STILL cut off ("... ") after the normal run.
#
# HOW TO USE (one line, nothing else in your code changes):
#     put this file next to fk_collect.py and add, at the very END of fk_collect.py:
#         import fk_cut_fix  # noqa  (wraps collect_all_sections)
#
# Why it is needed
# ----------------
# The Overall list only shows the first ~200 characters of a long review ("...quite ..."). The scraper completes
# those texts from the same review in a TOPIC list (click card -> 'Complete Review' panel). When that panel read
# fails once (timing, stale panel) the review stays at its 200-character preview, and nothing tries again.
#
# What this does (runs ONCE, after everything else is finished; never changes a review that is complete):
#   1. finds reviews whose text still ends in '...' (about 150+ characters) or is flagged Truncated;
#   2. looks up which topic lists showed that review (the 'Source Sections' value the report already has);
#   3. reopens just those lists, scrolls to the review, opens ITS Complete Review panel and reads the full text;
#   4. replaces the text only if the new text starts with the old one and is longer.
# Any error inside this step is caught: the original result is returned unchanged.
# Optional fk_config.json settings (defaults in brackets):
#   complete_cut_reviews [true]   cut_fix_seconds [600]   cut_fix_max_lists [8]
#   cut_fix_scan_limit [400]      cut_fix_max_rounds [60] cut_fix_min_length [150]
#   (uses your existing parallel_workers: helper Chromes read different lists at the same time)
import logging
import queue
import re
import threading
import time

import fk_collect as fk

log = logging.getLogger("fk")

_ELL = re.compile(r"(\.\.\.|\u2026)\s*$")
_SORT_BY_LABEL = {v: k for k, v in fk.SORT_LABELS.items()}
_NEEDED = ("_pf_open_read", "select_topic", "select_sort_order", "reload_reviews",
           "scroll_down", "wait_for_change", "date_count", "_js")


def _is_suspect(r, min_len):
    txt = str(r.get("Review Description") or "")
    if txt in ("", "N/A"):
        return False
    return bool(r.get("Truncated")) or (bool(_ELL.search(txt)) and len(txt) >= min_len)


def _lists_of(r):
    """'Bass: Latest, Most Helpful | Overall: Latest' -> [('Bass','MOST_RECENT'), ('Bass','MOST_HELPFUL')]."""
    out = []
    for part in str(r.get("Source Sections") or "").split(" | "):
        topic, _, sorts = part.partition(": ")
        topic = topic.strip()
        if not topic or topic == "Overall":
            continue
        for s in sorts.split(","):
            key = _SORT_BY_LABEL.get(s.strip())
            if key and (topic, key) not in out:
                out.append((topic, key))
    return out


def _card_matches(c, r):
    """Is topic-list card `c` (from fk_panel_fix._TAG_JS) probably review `r`?"""
    if not fk._names_match({"User Name": c.get("name", "")}, r):
        return False
    key = fk._flat(c.get("key", ""))
    city = fk._flat(r.get("Location"))
    if city and city not in key:
        return False
    prefix = fk._flat(c.get("prefix", ""))[:18]
    in_text = len(prefix) >= 8 and prefix in fk._text_of(r)
    if fk._flat(r.get("User Name")) in fk.GENERIC_NAMES:      # 'Flipkart Customer' is not unique
        return in_text
    return True        # the panel text is checked against the old text before anything is replaced


def _adopt(host, data):
    body = str(data.get("body") or "").strip()
    if not body:
        return False
    if data.get("cut") and not _ELL.search(body):
        body += "\u2026"
    new, old = fk._flat(body), fk._flat(host.get("Review Description"))
    if len(new) <= len(old) or not new.startswith(old[:20]):
        return False                                           # a different review, or nothing gained
    if _ELL.search(body) and len(new) < len(old) + 20:
        return False
    host["Review Description"] = body
    host["Truncated"] = bool(data.get("cut"))
    host["Full Text Source"] = "Retry through topic list (Complete Review panel)"
    if str(host.get("Short Review") or "N/A") == "N/A" and data.get("title"):
        host["Short Review"] = data["title"]
    return True


def _scan_list(page, todo, settings, deadline, fp):
    """Scroll the open list; open the panel only of cards that match a still-cut review. Returns completed hosts."""
    limit = int(settings.get("cut_fix_scan_limit", 400))
    max_rounds = int(settings.get("cut_fix_max_rounds", 60))
    patience = int(fk._cfg(settings, "scroll_patience"))
    tried, done, stagnant, rounds, recoveries = set(), [], 0, 0, 0
    todo = list(todo)
    while todo and rounds < max_rounds and not fk._expired(deadline):
        for c in (page._js(fp._TAG_JS, limit, False) or []):
            if not todo or fk._expired(deadline):
                break
            if c["key"] in tried:
                continue
            host = next((r for r in todo if _card_matches(c, r)), None)
            if host is None:
                continue
            tried.add(c["key"])
            data = page._pf_open_read(c)
            if data and _adopt(host, data):
                done.append(host)
                todo.remove(host)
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
            if recoveries < 2 and callable(more) and more():      # loader still showing: list not finished
                recoveries += 1
                try:
                    page.nudge_scroll()
                except Exception:
                    pass
                stagnant = max(0, stagnant - 1)
                continue
            break
    return done


def _assign(pending, plan, tried):
    """Give every still-cut review to ONE list (its best untried one), so parallel browsers never repeat work."""
    groups = {}
    for r in pending:
        for lst in plan:
            if lst in _lists_of(r) and (id(r), lst) not in tried:
                groups.setdefault(lst, []).append(r)
                tried.add((id(r), lst))
                break
    return [(t, so, todo) for (t, so), todo in groups.items()]


def _read_group(pg, state, t, sort, todo, settings, deadline, fp, log_prefix=""):
    """Open list t/sort on browser `pg` and complete what it can. Returns completed hosts (never raises)."""
    try:
        ok = True if state["topic"] == t else bool(pg.select_topic(t))
        if not ok:
            pg.reload_reviews()
            ok = bool(pg.select_topic(t))
        state["topic"] = t if ok else None
        if not ok or not pg.select_sort_order(sort):
            return [], False
        return _scan_list(pg, todo, settings, deadline, fp), True
    except Exception as exc:
        state["topic"] = None
        log.warning("cut-fix: list %s / %s skipped: %s", t, sort, str(exc)[:100])
        return [], False


def complete_cut_reviews(page, settings, reviews, info):
    if not settings.get("complete_cut_reviews", True):
        return reviews
    min_len = int(settings.get("cut_fix_min_length", 150))
    suspects = [r for r in reviews if _is_suspect(r, min_len)]
    stats = {"suspects": len(suspects), "completed": 0, "lists_visited": 0, "not_in_topic_lists": 0, "browsers": 1}
    info["cut_fix"] = stats
    if not suspects:
        return reviews
    import fk_browser  # noqa: F401  (loads fk_panel_fix through its last line)
    import fk_panel_fix as fp
    if not all(callable(getattr(page, n, None)) for n in _NEEDED):
        log.info("cut-fix: this page object cannot open reviews again; %d cut review(s) left as they are", len(suspects))
        return reviews
    pending = [r for r in suspects if _lists_of(r)]
    stats["not_in_topic_lists"] = len(suspects) - len(pending)
    plan = []
    for r in pending:
        for lst in _lists_of(r):
            if lst not in plan:
                plan.append(lst)
    plan.sort(key=lambda l: -sum(1 for r in pending if l in _lists_of(r)))
    plan = plan[:int(settings.get("cut_fix_max_lists", 12))]
    own = time.time() + float(settings.get("cut_fix_seconds", 1200))
    deadline = min(settings.get("deadline_epoch") or own, own)
    log.info("cut-fix: %d review(s) still cut off (%d seen in topic lists); %d candidate list(s)",
             len(suspects), len(pending), len(plan))
    try:
        page.reload_reviews()
    except Exception:
        pass

    # same idea as your parallel_workers: helper Chromes (page.clone()) take lists from a shared queue
    workers = max(1, int(settings.get("parallel_workers", 1)))
    lock = threading.Lock()
    states = {id(page): {"topic": None}}
    clones = []
    tried = set()
    first_round = True
    try:
        while pending and not fk._expired(deadline):
            groups = _assign(pending, plan, tried)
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
                        log.warning("cut-fix: helper browser %d unavailable (%s)", n, str(exc)[:100])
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
                    log.info("cut-fix: list %s / %s (%d review(s) to complete)", t, so, len(todo))
                    done, visited = _read_group(pg, states[id(pg)], t, so, todo, settings, deadline, fp)
                    with lock:
                        stats["lists_visited"] += 1 if visited else 0
                        for host in done:
                            if host in pending:
                                pending.remove(host)
                                stats["completed"] += 1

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
    left = [r for r in reviews if _is_suspect(r, min_len)]
    log.info("cut-fix: completed %d of %d; lists visited %d; browsers %d",
             stats["completed"], len(suspects), stats["lists_visited"], stats["browsers"])
    if left:
        log.warning("cut-fix: still cut off (%d): %s", len(left),
                    "; ".join(f"{r.get('User Name')} ({r.get('Ratings')}*)" for r in left[:15]))
    return reviews


_orig = fk.collect_all_sections


def collect_all_sections(page, selectors, settings, base_url=None, window=None, today=None):
    reviews, info = _orig(page, selectors, settings, base_url, window, today)
    try:
        reviews = complete_cut_reviews(page, settings, reviews, info)
    except Exception as exc:                       # never lose the normal result because of this extra step
        log.warning("cut-fix skipped: %s", str(exc)[:150])
    return reviews, info


collect_all_sections.__doc__ = _orig.__doc__
fk.collect_all_sections = collect_all_sections