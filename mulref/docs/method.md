# MulRef: how the reference packet is built

A packet is the text appended to the agent's prompt. It shows verbatim excerpts of historical step definitions from the
agent's own workspace, chosen so that the words of the requirement's steps are covered, and then repeats the prompt's work
order (steps A, B and C). Nothing is generated:
every excerpt line is a line of a workspace file.

## Inputs of one target

* the prompt the agent receives: the requirement, the accepted answer boundary, for Go the native suite interface (file to
  write, package, test function name, build tags), and the work order. The packet repeats the work order's steps verbatim at its end
  (`task.py`, `work_order_steps`), so the prompt must contain the lines "A. Draft now.", "B. Check narrowly." and "C. Fix and finish.";
* the steps of the requirement (expanded over the rows of a scenario outline), each flagged *bound* when existing step code
  at the accepted paths already defines it;
* the workspace the agent can read; only its historical test files are read (no production code, no target test, no outcome).

## 1. Step units

The test files are Python modules directly in `features/steps`, Go `*_test.go` files, Java files below `src/test/java`.
A **step unit** is one step definition: a pattern and the handler that runs it.

* Python (behave): a function or class decorated `given`, `when`, `then` or `step` with a literal pattern.
* Go (godog): a `Step`, `Given`, `When`, `Then`, `And` or `But` registration with a static pattern, in a package that imports
  godog. The handler is a named function or method, or an inline function literal.
* Java (Cucumber-JVM): a method with a step annotation and a static pattern, or a cucumber-java8 lambda registration.

A unit has a role (given, when, then, or generic). Its **helpers** are the declarations its handler (and, in Go and for
Java lambdas, its registration statement) refers to, found by name inside the same module / package / class hierarchy
(Python: also in a steps module it imports from) and followed to depth 2; other step definitions are never helpers.
Its **context lines** are, in every file involved, the package clause or line, the import lines that bind a name the handler
or any of its helpers uses (Python: also `__future__` imports; Go: also the frame of the import block, and dot imports;
Java: also star imports), and in Java the header and closing lines of the enclosing classes.

Python only: units whose handler loads a test resource (`test_docx('name')`, `test_file('name')`) that is not in
`features/steps/test_files` of the workspace are dropped, because the agent cannot see that resource; a call with a
non-literal argument counts as missing.

## 2. Words and weights

The features of a target are the words of its Gherkin steps (Given/When/Then, expanded over outline rows); a feature is a
(step, word) pair. Feature and scenario titles are not features: they only enter the BM25 tie-break of section 4.

Step words are the lower-case words of a step text, after removing quoted strings, `<placeholders>` and words with digits,
splitting camelCase, folding a plural ending, and dropping words shorter than 2 letters and a short stop list.
The words of a unit are its pattern words (regex and placeholder syntax removed) plus the words of the identifiers its handler
body uses (snake_case and camelCase split, minus a fixed list of code words (self, context, ctx, assert, none, true, false, nil, err, len, str, int, isinstance, fmt, errorf, sprintf, string, bool, return, func, def, var, let, new, got, expected, actual) and the stop list; the list is fixed, nothing is computed per workspace).
The weight of a word is ln(1 + (N + 1) / (n + 0.5)), N units in the workspace, n of them containing the word.

## 3. Qualifying and coverage

A unit **qualifies** for a step if it shares at least *min shared words* words with the step (a step with fewer words needs
all of them) and, when the step is a Given, When or Then, the unit has the same role or a generic one.
A step word is **covered** when a chosen unit that qualifies for that step contains it.
Coverage is the weight share of covered step words over all step words, bound steps counting as fully covered.

## 4. The loop

The first reference is chosen by the same gain as every later one, with the whole gap as the query; BM25 only breaks ties.

Repeat up to *max units* times:

1. Stop if coverage has reached the *coverage target* (when there is one).
2. The gap is every uncovered (step, word) pair. Round 1 queries with all of it; later rounds query with the 20 heaviest
   distinct uncovered words, each with every step where it is still uncovered.
3. Each unit not yet chosen gets a **gain**: the summed weight of the distinct query words it contains for steps it qualifies
   for. Units with no gain, or with fewer than *min new words* query words, are not candidates.
4. Candidates are ordered by gain (rounded to 9 decimals), then units in the answer file's package (Go) or below the
   acceptance root before others, then higher BM25 score (k1 1.5, b 0.75) of the unit text (pattern and handler code) against
   the feature title, scenario title and step texts, then shorter text, then unit id.
5. In that order, at most 40 candidates are tried; the first that fits the byte budget in one of the *helper code* modes
   (in order) is chosen. If none fits, stop.

If no unit was chosen, **convention example**: the two units nearest to the answer file and best by BM25 are shown
(signature only, else without helpers) if they fit.

## 5. Excerpts

For each chosen unit the lines kept are its handler declaration (Python: with its decorators; Go and Java: with a leading
doc comment) or, if the handler is inline, its registration statement; in Go always the registration statement too; the helpers, whole or signature only, according to
the mode; and the context lines of every file shown. Files appear in order of first use. In a file, runs of kept lines
separated only by blank lines are joined, other gaps become a marker line (`...` in Python, with the indentation of the first
hidden line; `// ...` in Go and Java), and consecutive blank lines collapse to one.

A block is `repo/<path> (lines a-b, c) [label]` and a code fence. The label says how the file relates to the answer file:
Go: compiled together with it / same package, not compiled / same directory but excluded by package clause or build
constraint / another package; Java: inside the accepted root (loaded with your step classes) / outside; Python: a step module
(behave loads it together with your step files: do not register its patterns again) / not a step module. For Go answer files that do not exist yet,
the import specs named `testing` and `godog` are also kept in every shown file.

**Byte budget.** The budget limits header sentence + blocks + closing sentence, with every scope label counted. The repeated work order steps are not counted.

## 6. The packet

Header sentence, blank line, blocks separated by blank lines, blank line, the closing sentence "Use the excerpts above for
step A of the WORK ORDER. The WORK ORDER's steps again:" and then steps A, B and C copied byte for byte from the prompt.
If nothing is shown there is no packet.

## 7. Go targets whose answer file already exists in the workspace

The loop runs with these changes: step words that appear among the identifiers of the existing file count as covered before
round 1; a candidate must contain at least 2 uncovered query words; there is no convention example; the testing/godog
import specs are not added to the context lines. The packet is the header sentence and the blocks, with a single newline
after the last block and no closing sentence or steps. If the file has lines that hold only spaces (a hollowed-out file),
the packet ends, after a blank line, with one sentence:
`The import block of <file> lists neither "testing" nor "github.com/cucumber/godog": add both when you write func <name>.`
A target where no unit qualifies gets that sentence alone, or no packet if the file is not hollowed out.

## Parameters

| | Python | Go | Java |
|---|---|---|---|
| test files | `features/steps/*.py` | `*_test.go` | `src/test/java/**/*.java` |
| byte budget | 3000 | 5000 | 5000 |
| coverage target | none | 0.85 | none |
| min shared words | 1 | 1 | 2 |
| helper code (preference) | none | none | full, signature, none |
| min new words | 1 | 1 (2 if the answer file exists) | 1 |
| other | missing-resource units dropped | testing/godog imports kept | none |

All languages: at most 10 units, 40 candidates tried per round, 20 words in the gap query, 2 units in a convention example.
The values are in `src/multiref/config.json`.

## Where it is in the code

Step units: `languages/` (one module per language). Words: `textutil.py`. The loop: `retrieval.py`. Excerpts, labels, byte
budget: `render.py`. Packet assembly and the rules for an existing answer file: `builder.py`. Inputs of a target: `task.py`.
Values: `config.json`.
