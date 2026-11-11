"""Gap-guided iterative retrieval of step units.

Features are the *words* of each step of the requirement (weighted by inverse document frequency over the step units of
the workspace).  A step word is covered when some chosen unit that qualifies for that step contains it.  The loop repeats:

  1. the gap is every uncovered (step, word) pair; round 1 queries with all of them, later rounds with the 20 heaviest
     distinct uncovered words (each with every step where it is still uncovered);
  2. every candidate unit that is not chosen yet gets a gain, the summed weight of the distinct query words it covers for
     steps it qualifies for; units covering fewer than ``min_new_words`` query words are not candidates;
  3. candidates are ordered by gain, then by closeness to the answer file (same package / acceptance root), then by BM25 score
     of the full requirement, then by shorter text, then by id; the first one that fits the byte budget is added (trying the
     helper modes in the language's order of preference);
  4. the loop stops when coverage reaches the language's target, when nothing has gain, when nothing fits, or after
     ``max_units`` units.

A unit qualifies for a step when they share ``min_shared_words`` words (a step with fewer words needs all of them) and, if
the step has a Given/When/Then role, the unit's role is the same or generic.  A unit's words are the words of its pattern
plus the words of the identifiers its body uses.  If no unit was chosen at all, two units (nearest to the answer file, best
BM25 score) are shown as a convention example, unless that fallback is switched off.
"""
import math
import re
from collections import Counter
from pathlib import PurePosixPath

from .textutil import code_tokens, tokens

TIE_DIGITS = 9                 # gains and BM25 scores are compared after rounding to this many decimals
COVERAGE_EPSILON = 1e-12
BM25_STOP = set("a an the this that these those to of and or in on at by with for from is are be been being as it its into when "
                "then than not no should must can will would could verify verifies ensure ensures correctly method test "
                "objective preconditions expected results given using use public private protected static void class import "
                "package return new final throws org com java junit true false null".split())


def _bm25_words(text):
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    return [t for t in re.findall(r"[a-z][a-z0-9]*", text.lower()) if len(t) > 1 and t not in BM25_STOP]


class TieBreakBM25:
    """Okapi BM25 (k1 1.5, b 0.75) of unit texts, used only to order candidates whose gain and scope are equal."""

    def __init__(self, docs):
        self.tf = {k: Counter(_bm25_words(v)) for k, v in docs.items()}
        self.len = {k: sum(c.values()) for k, c in self.tf.items()}
        n = len(docs)
        self.avg = (sum(self.len.values()) / max(1, n)) or 1
        df = Counter(t for c in self.tf.values() for t in c)
        self.idf = {t: math.log(1 + (n - d + .5) / (d + .5)) for t, d in df.items()}

    def scores(self, query):
        q = Counter(_bm25_words(query))
        return {k: sum(self.idf.get(t, 0) * c.get(t, 0) * 2.5 / (c.get(t, 0) + 1.5 * (.25 + .75 * self.len[k] / self.avg)) * qt
                       for t, qt in q.items()) for k, c in self.tf.items()}


def unit_text(workspace, unit):
    """Pattern and handler code of a unit (the registration statement if the handler is written inline)."""
    parts = [unit.pattern]
    if unit.handler:
        d = workspace.decls[unit.handler]
        parts.append(workspace.code(d.path, d.first, d.last))
    elif unit.registration:
        parts.append(workspace.code(*unit.registration))
    return "\n".join(parts)


def same_scope(language, path, suite):
    """1 if the file is in the answer file's package (Go) or below the acceptance root, else 0."""
    if language == "go":
        return int(bool(suite.package_dir) and str(PurePosixPath(path).parent) == suite.package_dir)
    root = (suite.acceptance_root or "").rstrip("/")
    return int(bool(root) and (str(PurePosixPath(path).parent) == root or path.startswith(root + "/")))


def select(workspace, clauses, titles, *, suite, params, settings, fits, known_words=(), min_new_words=1,
           convention_example=True):
    """Choose step units for a requirement; returns the chosen [(Unit, helper mode)] in the order chosen.

    clauses        [Clause]: the steps of the requirement (text, already bound by existing code, role)
    titles         feature and scenario titles (part of the BM25 tie-break query)
    params         LanguageSettings of the workspace's language
    fits           fits(entries) -> True if the packet for these (unit, helper mode) entries is within the byte budget
    known_words    step words that count as covered before the first round
    min_new_words  a candidate must cover at least this many distinct query words
    convention_example  show two units as an example when no unit was chosen
    """
    language, units = workspace.language, workspace.units
    by_id = {u.id: u for u in units}
    words = {u.id: set(tokens(u.pattern, pattern=True)) | set(code_tokens(u.identifiers)) for u in units}
    df = Counter(t for w in words.values() for t in w)
    idf = lambda t: math.log(1 + (len(units) + 1) / (df.get(t, 0) + 0.5))
    step_words = {c.index: set(tokens(c.text)) for c in clauses}
    weight = {i: sum(idf(t) for t in sorted(step_words[i])) for i in step_words}
    bound = {c.index for c in clauses if c.bound}
    active = [c.index for c in clauses if not c.bound and step_words[c.index]]
    total = sum(weight.values()) or 1.0
    bound_weight = sum(weight[i] for i in bound)
    roles = {c.index: c.role for c in clauses}

    def qualifies(unit, i):
        if roles[i] and unit.role not in (None, "step") and unit.role != roles[i]:
            return False        # a Given definition does not count for a Then step; generic step definitions count for all
        return len(step_words[i] & words[unit.id]) >= min(params.min_shared_words, len(step_words[i]))

    ok = {(u.id, i): qualifies(u, i) for u in units for i in active}
    texts = {u.id: unit_text(workspace, u) for u in units}
    bm25_requirement = TieBreakBM25(texts).scores("\n".join([t for t in titles if t] + [c.text for c in clauses]))
    scope = {u.id: same_scope(language, u.path, suite) for u in units}
    covered = {i: step_words[i] & set(known_words) for i in active}

    def coverage():
        return (bound_weight + sum(idf(t) for i in active for t in sorted(covered[i]))) / total

    entries = []
    for rnd in range(settings.max_units):
        if params.coverage_target is not None and coverage() >= params.coverage_target - COVERAGE_EPSILON:
            break
        gap = [(i, t) for i in active for t in step_words[i] if t not in covered[i]]
        gap.sort(key=lambda p: (-idf(p[1]), p[0], p[1]))
        if rnd == 0:
            query = gap
        else:
            heaviest = []
            for _, t in gap:
                if t not in heaviest:
                    heaviest.append(t)
            heaviest = set(heaviest[:settings.gap_words])
            query = [(i, t) for i, t in gap if t in heaviest]
        if not query:
            break
        chosen = {unit.id for unit, _ in entries}
        gains = {}
        for u in units:
            if u.id in chosen:
                continue
            new = {t for i, t in query if t in words[u.id] and ok[(u.id, i)]}
            if new and len(new) >= min_new_words:
                gains[u.id] = sum(idf(t) for t in sorted(new))
        order = sorted(gains, key=lambda k: (-round(gains[k], TIE_DIGITS), -scope[k], -round(bm25_requirement[k], TIE_DIGITS),
                                            len(texts[k]), k))
        accepted = None
        for uid in order[:settings.max_candidates_tried]:
            accepted = next(((by_id[uid], mode) for mode in params.helper_code if fits(entries + [(by_id[uid], mode)])), None)
            if accepted:
                break
        if accepted is None:
            break
        entries.append(accepted)
        for i in active:
            if ok[(accepted[0].id, i)]:
                covered[i] |= step_words[i] & words[accepted[0].id]
    if not entries and convention_example:
        nearest = sorted(units, key=lambda u: (-scope[u.id], -round(bm25_requirement[u.id], TIE_DIGITS), u.id))
        for u in nearest:
            if len(entries) >= settings.convention_example_units:
                break
            mode = next((m for m in ("signature", "none") if fits(entries + [(u, m)])), None)
            if mode:
                entries.append((u, mode))
    return entries
