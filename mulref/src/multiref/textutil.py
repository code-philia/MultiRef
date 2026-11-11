"""Words of step texts and of code identifiers.

``tokens`` turns a step text (or a step pattern) into the set of its content words: quoted strings, placeholders and words
with digits are dropped, camelCase is split, a plural ending is folded, and a short stop list is removed.  ``code_tokens``
applies the same rules to the identifiers a step body uses, minus a fixed list of code words (``CODE_STOP``).
"""
import re

STOPWORDS = frozenset("a an the is are be to of and or with in on for that it its i should has have as by at from "
                      "this then when given".split())
CODE_STOP = frozenset("self context ctx assert none true false nil err len str int isinstance fmt errorf sprintf string bool "
                      "return func def var let new got expected actual".split())


def fold_plural(word):
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("ches", "shes", "sses", "xes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss") and not word.endswith("us"):
        return word[:-1]
    return word


def tokens(text, pattern=False):
    """Sorted tuple of the distinct content words of a step text; ``pattern=True`` first removes the regex and
    {placeholder} syntax of a step pattern."""
    s = text
    if pattern:
        s = re.sub(r"\{[^}]*\}", " ", s)
        s = re.sub(r"\((?:[^()]|\([^()]*\))*\)", " ", s)
        s = re.sub(r"(?<![A-Za-z0-9]):[a-zA-Z_]+", " ", s)
        s = s.replace("^", " ").replace("$", " ")
    s = re.sub(r'"[^"]*"|\'[^\']*\'', " ", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"[A-Za-z]*\d[\w.]*", " ", s)
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s).lower()
    return tuple(sorted({fold_plural(t) for t in re.split(r"[^a-z]+", s) if len(t) > 1 and t not in STOPWORDS}))


def code_tokens(identifiers):
    """Sorted tuple of the distinct words of a collection of code identifiers (snake_case and camelCase split)."""
    out = set()
    for ident in identifiers:
        s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", ident)
        s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", s).lower()
        for t in re.split(r"[^a-z]+", s):
            if len(t) > 1 and t not in STOPWORDS and t not in CODE_STOP:
                out.add(fold_plural(t))
    return tuple(sorted(out))
