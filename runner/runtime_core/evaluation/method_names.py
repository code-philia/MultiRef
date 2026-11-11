"""Evaluator-only explicit called-method name precision, recall, and F1.

The metric uses *sets*, not invocation counts. Helpers and assertions count;
property accesses, implicit constructors, and unqualified free functions do not.
Names are case-sensitive for Python and case-folded for PHP. This is source
similarity, not execution correctness or the official qualified API metric.
No candidate or gold implementation is imported or executed.
"""
from __future__ import annotations

import ast
import re
import string
from collections.abc import Iterable, Mapping
from typing import Any

SCORE_KEYS = ("precision", "recall", "f1")


def score_names(gold: Iterable[str], candidate: Iterable[str] | None) -> dict[str, Any]:
    """Empty gold and missing evidence are N/A; an observed empty candidate is zero."""
    gold = set(gold)
    if candidate is None:
        return {**dict.fromkeys(SCORE_KEYS), "state": "unscored_candidate_unavailable"}
    candidate = set(candidate)
    matched = len(gold & candidate)
    counts = {"gold": len(gold), "candidate": len(candidate), "matched": matched}
    if not gold:
        return {**dict.fromkeys(SCORE_KEYS), **counts, "state": "not_applicable_empty_gold"}
    return {
        "precision": matched / len(candidate) if candidate else 0.0,
        "recall": matched / len(gold), "f1": 2 * matched / (len(gold) + len(candidate)),
        **counts, "state": "measured",
    }


def python_called_names(node: ast.AST) -> set[str]:
    return {n.func.attr for n in ast.walk(node)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}


def _pattern(pattern: str, matcher: str) -> re.Pattern[str]:
    if matcher == "re":
        return re.compile(pattern)
    if matcher != "parse":
        raise ValueError("unsupported_matcher")
    parts, seen = [], set()
    for literal, name, fmt, conversion in string.Formatter().parse(pattern):
        parts.append(re.escape(literal))
        if name is None:
            continue
        if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name) or fmt or conversion:
            raise ValueError("unsupported_typed_or_custom_parse_field")
        parts.append("(?P=" + name + ")" if name in seen else "(?P<" + name + ">.+?)")
        seen.add(name)
    return re.compile("".join(parts), re.S)


def parse_python(files: Mapping[str, str]) -> dict[str, Any]:
    """Index direct top-level Behave step bodies without running decorators.

    Literal/untyped named parse fields and explicit regex are supported. Typed
    converters, cfparse, and dynamic decorators are not guessed: their presence
    makes the scenario score unscored, as in the study protocol.
    """
    roots, errors, unsupported, full_names = [], [], [], set()
    for path, source in sorted(files.items()):
        if not path.endswith(".py"):
            continue
        try:
            tree = ast.parse(source, filename=path)
        except SyntaxError:
            errors.append(path)
            continue
        full_names.update(python_called_names(tree))
        matcher = "parse"
        for node in tree.body:
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                call = node.value
                if isinstance(call.func, ast.Name) and call.func.id == "use_step_matcher":
                    matcher = call.args[0].value if call.args and isinstance(call.args[0], ast.Constant) else "unknown"
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            patterns = []
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call):
                    continue
                role = decorator.func.id if isinstance(decorator.func, ast.Name) else (
                    decorator.func.attr if isinstance(decorator.func, ast.Attribute) else None)
                if role not in ("given", "when", "then", "step"):
                    continue
                if not decorator.args or not isinstance(decorator.args[0], ast.Constant) or not isinstance(decorator.args[0].value, str):
                    unsupported.append({"path": path, "line": node.lineno, "reason": "nonliteral_pattern"})
                    continue
                try:
                    patterns.append((role, _pattern(decorator.args[0].value, matcher)))
                except (ValueError, re.error) as error:
                    unsupported.append({"path": path, "line": node.lineno, "reason": str(error)})
            if patterns:
                roots.append({"key": (path, node.lineno), "patterns": patterns,
                              "called_names": python_called_names(ast.Module(body=node.body, type_ignores=[]))})
    return {"roots": roots, "full_names": full_names, "parse_errors": errors,
            "unsupported": unsupported, "source_files": sum(p.endswith(".py") for p in files)}


def _python_bound(parsed: Mapping[str, Any], clauses: Iterable[Mapping[str, str]]) -> dict[str, Any]:
    selected, counts = {}, []
    for clause in clauses:
        if clause["keyword"] not in ("given", "when", "then", "step"):
            raise ValueError("Use official expanded/normalized Given/When/Then clauses, not And/But or outlines")
        hits = [r for r in parsed["roots"]
                if any((role == "step" or role == clause["keyword"]) and pattern.fullmatch(clause["text"])
                       for role, pattern in r["patterns"])]
        counts.append(len(hits))
        selected.update({r["key"]: r for r in hits})
    names = set().union(*(r["called_names"] for r in selected.values())) if selected else set()
    return {"names": names, "binding_counts": counts, "missing_clauses": sum(n == 0 for n in counts),
            "ambiguous_clauses": sum(n > 1 for n in counts), "distinct_bound_functions": len(selected)}


def compare_python(gold_files: Mapping[str, str], candidate_files: Mapping[str, str],
                   clauses: Iterable[Mapping[str, str]]) -> dict[str, Any]:
    clauses = list(clauses)
    gold, candidate = parse_python(gold_files), parse_python(candidate_files)
    gr, cr = _python_bound(gold, clauses), _python_bound(candidate, clauses)
    reasons = []
    if gold["parse_errors"] or candidate["parse_errors"]:
        reasons.append("source_syntax_error")
    if gold["unsupported"] or candidate["unsupported"]:
        reasons.append("unsupported_step_pattern")
    if gr["missing_clauses"] or gr["ambiguous_clauses"]:
        reasons.append("gold_binding_missing_or_ambiguous")
    score = score_names(gr["names"], cr["names"])
    if reasons:
        score = {**dict.fromkeys(SCORE_KEYS), "state": "unscored_incomplete_static_binding", "reasons": reasons,
                 "partial_gold_name_count": len(gr["names"]), "partial_candidate_name_count": len(cr["names"])}
    return {
        "scenario_bound_explicit_called_names": score,
        "full_submitted_vs_full_released_gold": score_names(gold["full_names"], candidate["full_names"]),
        "source_files": candidate["source_files"], "parse_error_files": candidate["parse_errors"],
        "unsupported_patterns": candidate["unsupported"], "gold_unsupported_patterns": gold["unsupported"],
        "task_binding": {"expanded_clause_occurrences": len(clauses),
                         "gold": {k: v for k, v in gr.items() if k != "names"},
                         "candidate": {k: v for k, v in cr.items() if k != "names"}},
    }


def _walk(node):
    yield node
    for child in node.children:
        yield from _walk(child)


def php_called_names(node) -> set[str]:
    """Extract tree-sitter member/scoped names, including nullsafe calls."""
    names = set()
    for item in _walk(node):
        if item.type not in ("member_call_expression", "nullsafe_member_call_expression", "scoped_call_expression"):
            continue
        name = item.child_by_field_name("name")
        if name is None:
            continue
        text = name.text.decode("utf-8").casefold().rsplit("\\", 1)[-1]
        if re.fullmatch(r"[a-zA-Z_\x80-\uffff][a-zA-Z_0-9\x80-\uffff]*", text):
            names.add(text)
    return names


def parse_php(files: Mapping[str, str]) -> dict[str, Any]:
    """Return opaque method keys and annotations for an exact framework matcher.

    Install the optional PHP parser dependencies. Matching annotations requires
    the target project's real matcher (PCRE2 / Behat PatternTransformer); Python
    regex is deliberately not substituted for PHP regular expressions.
    """
    import tree_sitter
    import tree_sitter_php
    parser = tree_sitter.Parser(tree_sitter.Language(tree_sitter_php.language_php()))
    methods, errors, full_names = [], [], set()
    annotations = re.compile(r"@(Given|When|Then)\s+([^\n\r]+)")
    for path, code in sorted(files.items()):
        if not path.endswith(".php"):
            continue
        root = parser.parse(code.encode()).root_node
        if root.has_error:
            errors.append(path)
        full_names.update(php_called_names(root))
        for node in _walk(root):
            if node.type != "method_declaration":
                continue
            previous = node.prev_named_sibling
            doc = previous.text.decode() if previous is not None and previous.type == "comment" else ""
            patterns = [p.strip().removesuffix("*/").rstrip() for _, p in annotations.findall(doc)]
            body = node.child_by_field_name("body")
            methods.append({"key": f"m{len(methods)}", "path": path, "start_byte": node.start_byte,
                            "patterns": patterns, "called_names": php_called_names(body) if body is not None else set()})
    return {"methods": methods, "parse_errors": errors, "full_names": full_names}


def compare_php_bound(gold: Mapping[str, Any], candidate: Mapping[str, Any],
                      gold_hits: Mapping[str, Iterable[str]], candidate_hits: Mapping[str, Iterable[str]],
                      clauses: Iterable[str], *, unknown_gold: Iterable[str] = (),
                      unknown_candidate: Iterable[str] = ()) -> dict[str, Any]:
    """Score exact matcher results; no transitive helper inlining.

    PHP protocol aggregates all matched direct bodies and reports ambiguous
    bindings as diagnostics. Python's gold-ambiguity N/A rule is separate.
    Unknown patterns yield N/A. PHP syntax errors are retained as diagnostics;
    native validity is an independent gate, matching the validated study.
    """
    clauses = list(clauses)
    unknown_gold, unknown_candidate = list(unknown_gold), list(unknown_candidate)
    for parsed, hits in ((gold, gold_hits), (candidate, candidate_hits)):
        keys = {m["key"] for m in parsed["methods"]}
        if any(set(hit) - keys for hit in hits.values()):
            raise ValueError("Matcher returned an unknown function key")
    gkeys = set().union(*(set(gold_hits.get(c, ())) for c in clauses))
    ckeys = set().union(*(set(candidate_hits.get(c, ())) for c in clauses))
    gn = set().union(*(m["called_names"] for m in gold["methods"] if m["key"] in gkeys))
    cn = set().union(*(m["called_names"] for m in candidate["methods"] if m["key"] in ckeys))
    score = score_names(gn, cn)
    if unknown_gold or unknown_candidate:
        score = {**dict.fromkeys(SCORE_KEYS), "state": "unscored_unsupported_annotation_matching",
                 "unsupported_gold_patterns": len(unknown_gold), "unsupported_candidate_patterns": len(unknown_candidate)}
    return {"scenario_bound_explicit_called_names": score,
            "full_submitted_vs_full_released_gold": score_names(gold["full_names"], candidate["full_names"]),
            "binding_diagnostic": {"clauses": len(clauses),
                "missing": sum(not candidate_hits.get(c) for c in clauses),
                "ambiguous": sum(len(set(candidate_hits.get(c, ()))) > 1 for c in clauses),
                "matching_complete": not unknown_candidate},
            "syntax_parse_errors": candidate["parse_errors"]}
