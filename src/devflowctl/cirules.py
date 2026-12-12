"""Evaluate project CI `changes` rules to check whether an MR head must trigger a pipeline.

Used by `mr-create` `--no-pipeline-ok` when merging MRs with no head pipeline (e.g. docs-only
changes skipped by `changes` rules). Compares MR changed files against `changes` globs in
`.gitlab-ci.yml` (or the project's `ci_config_path`) plus `include: local` files.

This is a one-sided proof that a pipeline MUST exist: either an MR file matches a job's
`changes` pattern in an MR pipeline, or a job runs on every MR pipeline. Job `rules` follow
GitLab evaluation (first matching rule wins; `when: never` disables the job) with simple `if`
evaluation (`$CI_PIPELINE_SOURCE` is `"merge_request_event"`, source/target are known,
`$CI_COMMIT_BRANCH` is unset); unevaluable conditions stay as warnings attached to failures.
`workflow` rules gate whether an MR pipeline starts at all; `workflow` and `include` `changes`
match MR files, and `exists` checks files at the head commit. Unhandled constructs
(`only`/`except`, ruleless jobs, branch-push rules, cross-project includes) are reported as
unchecked rather than proven safe.

Uses an internal YAML parser so the package needs no YAML dependency beyond `tomli`. Supports
block style, flow sequences/mappings, quoted strings, block scalars (`|` and `>`), comments,
anchors/aliases, and the `<<` merge key; `!reference` tags in job rules mark the job as
incomplete in the report.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import vcs

#: Default CI config path at repository root used by GitLab unless `ci_config_path` overrides
#: it.
CONFIG = ".gitlab-ci.yml"

#: Top-level CI keys that are not job definitions.
KEYWORDS = frozenset({
    "default", "include", "stages", "variables", "workflow", "image", "services", "cache",
    "before_script", "after_script", "types", "spec",
})

#: MR pipeline source value for `$CI_PIPELINE_SOURCE`.
MR_EVENT = "merge_request_event"
#: Variables always defined in MR pipelines whose exact values are unknown during static checks.
#: Comparisons against unset or empty string still evaluate since these variables are non-empty;
#: `$CI_DEFAULT_BRANCH` stays here unless the project card specifies the branch.
MR_DEFINED = (
    "CI_MERGE_REQUEST_ID", "CI_MERGE_REQUEST_IID", "CI_MERGE_REQUEST_PROJECT_ID",
    "CI_MERGE_REQUEST_PROJECT_PATH", "CI_MERGE_REQUEST_PROJECT_URL", "CI_MERGE_REQUEST_REF_PATH",
    "CI_MERGE_REQUEST_SOURCE_PROJECT_ID", "CI_MERGE_REQUEST_SOURCE_PROJECT_PATH",
    "CI_MERGE_REQUEST_SOURCE_PROJECT_URL", "CI_MERGE_REQUEST_TITLE", "CI_MERGE_REQUEST_EVENT_TYPE",
    "CI_MERGE_REQUEST_DIFF_ID", "CI_MERGE_REQUEST_DIFF_BASE_SHA", "CI_OPEN_MERGE_REQUESTS",
    "CI_DEFAULT_BRANCH", "CI_COMMIT_SHA", "CI_COMMIT_SHORT_SHA", "CI_COMMIT_REF_SLUG",
    "CI_PROJECT_ID", "CI_PROJECT_PATH", "CI_PROJECT_NAME", "CI_PIPELINE_ID", "CI_PIPELINE_IID",
)
#: Variables specific to branch, tag, or external pull-request pipelines (unset in MR
#: pipelines).
MR_UNDEFINED = (
    "CI_COMMIT_BRANCH", "CI_COMMIT_TAG", "CI_COMMIT_TAG_MESSAGE",
    "CI_EXTERNAL_PULL_REQUEST_IID", "CI_EXTERNAL_PULL_REQUEST_SOURCE_BRANCH_NAME",
    "CI_EXTERNAL_PULL_REQUEST_TARGET_BRANCH_NAME",
)

#: Maximum MR files and pattern matches to include in the report; extras are summarized by
#: count.
FILES_SHOWN = 20
MATCHES_SHOWN = 10
#: Expansion limit for brace-glob patterns so malformed patterns cannot cause combinatorial
#: explosion.
BRACE_LIMIT = 256
#: Maximum `extends` inheritance depth (GitLab allows up to 11 levels).
EXTENDS_DEPTH = 11
#: GitLab `include` limits: up to 150 included files and 100 nesting levels.
INCLUDE_LIMIT = 150
INCLUDE_DEPTH = 100


class ParseError(ValueError):
    """Raised when input falls outside the supported YAML subset."""


@dataclass(frozen=True)
class Opaque:
    """Opaque value not expanded by the parser, such as a YAML tag or block scalar."""

    text: str


# -- YAML parsing ------------------------------------------------------------------------


@dataclass
class _Line:
    number: int
    indent: int
    text: str


def _uncomment(text: str) -> str:
    """Strip comments: `#` at line start or after whitespace outside quotes.

    Quotes open a quoted string only at value start (after whitespace, bracket, or comma),
    so mid-word apostrophes like `it's` stay literal.
    """
    quote = ""
    previous = " "
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            if quote == "'" and char == "'":
                if text[index + 1:index + 2] == "'":
                    index += 2
                    continue
                quote = ""
            elif quote == "\"" and char == "\\":
                index += 2
                continue
            elif quote == "\"" and char == "\"":
                quote = ""
        elif char in "\"'" and previous in " \t[{,":
            quote = char
        elif char == "#" and previous in " \t":
            return text[:index].rstrip()
        previous = char
        index += 1
    return text.rstrip()


def _logical_lines(text: str) -> list:
    """Logical lines as `(line_no, indent, text)` with comments stripped and blank lines skipped.
    """
    lines = []
    for number, raw in enumerate(str(text or "").replace("﻿", "", 1).splitlines(), 1):
        stripped = raw.lstrip(" ")
        content = _uncomment(stripped).strip()
        if content:
            lines.append(_Line(number, len(raw) - len(stripped), content))
    return lines


def _is_item(text: str) -> bool:
    """True if the line is a block sequence item (`"- value"` or bare `-`)."""
    return text == "-" or text.startswith(("- ", "-\t"))


def _quoted(text: str) -> tuple:
    """Parse a leading quoted string in `text` into `(value, trailing_text)`."""
    quote = text[0]
    value = []
    index = 1
    while index < len(text):
        char = text[index]
        if quote == "'" and char == "'":
            if text[index + 1:index + 2] == "'":
                value.append("'")
                index += 2
                continue
            return "".join(value), text[index + 1:]
        if quote == "\"" and char == "\\" and index + 1 < len(text):
            escaped = text[index + 1]
            value.append({"n": "\n", "t": "\t", "0": "\0"}.get(escaped, escaped))
            index += 2
            continue
        if quote == "\"" and char == "\"":
            return "".join(value), text[index + 1:]
        value.append(char)
        index += 1
    return None, ""


_PLAIN_KEY_END = re.compile(r":(?:\s|$)")


def _try_key(text: str):
    """Split a `"key: value"` line into `(key, value_text)`, or `None` if not a mapping entry."""
    if text[0] in "\"'":
        value, tail = _quoted(text)
        if value is None or not tail.startswith(":") or tail[1:2] not in ("", " ", "\t"):
            return None
        return value, tail[1:].strip()
    if text[0] in "[{&*!|>%@`,#":
        return None
    match = _PLAIN_KEY_END.search(text)
    if not match:
        return None
    return text[:match.start()].rstrip(), text[match.end():].strip()


class _Parser:
    """Parse block YAML logical lines into mappings, sequences, and scalars."""

    def __init__(self, lines: list):
        self.lines = lines
        self.index = 0
        self.anchors = {}

    def _peek(self):
        return self.lines[self.index] if self.index < len(self.lines) else None

    def document(self):
        if not self.lines:
            return {}
        node = self._block(self.lines[0].indent)
        extra = self._peek()
        if extra is not None:
            raise ParseError(f"строка {extra.number}: текст вне структуры документа")
        return node

    def _block(self, indent: int):
        line = self._peek()
        if _is_item(line.text):
            return self._sequence(line.indent)
        return self._mapping(line.indent)

    def _mapping(self, indent: int) -> dict:
        result, merged = {}, []
        while True:
            line = self._peek()
            if line is None or line.indent < indent:
                break
            if line.indent > indent or _is_item(line.text):
                raise ParseError(f"строка {line.number}: отступ не тот, что у соседних ключей")
            pair = _try_key(line.text)
            if pair is None:
                raise ParseError(f"строка {line.number}: ожидался ключ, а стоит \"{line.text[:40]}\"")
            key, rest = pair
            self.index += 1
            value = self._value(rest, indent, line)
            if key == "<<":
                merged.extend(value if isinstance(value, list) else [value])
            else:
                result[key] = value
        if not merged:
            return result
        # Merge key `<<`: explicit keys take precedence over merged keys, and earlier merges win
        # over later ones.
        combined = {}
        for source in merged:
            if not isinstance(source, dict):
                raise ParseError("ключ слияния << ссылается не на отображение")
            for key, value in source.items():
                combined.setdefault(key, value)
        combined.update(result)
        return combined

    def _sequence(self, indent: int) -> list:
        items = []
        while True:
            line = self._peek()
            if line is None or line.indent < indent or not _is_item(line.text):
                break
            if line.indent > indent:
                raise ParseError(f"строка {line.number}: отступ не тот, что у соседних элементов")
            rest = line.text[1:].strip()
            if not rest:
                self.index += 1
                following = self._peek()
                items.append(
                    self._block(following.indent)
                    if following is not None and following.indent > indent
                    else None
                )
                continue
            column = indent + len(line.text) - len(line.text[1:].lstrip())
            if _is_item(rest):
                # Nested sequence starting on a dash line, e.g. `"- - a"`.
                self.lines[self.index] = _Line(line.number, column, rest)
                items.append(self._sequence(column))
                continue
            if _try_key(rest) is not None:
                # Mapping whose first pair sits on a dash line, parsed as if the key began on a
                # new line at its column indent.
                self.lines[self.index] = _Line(line.number, column, rest)
                items.append(self._mapping(column))
                continue
            self.index += 1
            items.append(self._inline(rest, indent, line))
        return items

    def _value(self, rest: str, indent: int, line: _Line):
        """Parse a mapping key's value, where `rest` is the text after the colon on the key's line.
        """
        if rest:
            return self._inline(rest, indent, line)
        following = self._peek()
        if following is None:
            return None
        if following.indent > indent:
            return self._block(following.indent)
        if following.indent == indent and _is_item(following.text):
            return self._sequence(indent)
        return None

    def _inline(self, rest: str, indent: int, line: _Line):
        """Parse a value starting on a key or dash line."""
        if rest[0] == "&":
            name, _, tail = rest[1:].partition(" ")
            value = self._value(tail.strip(), indent, line)
            self.anchors[name] = value
            return value
        if rest[0] == "*":
            name = rest[1:].strip()
            if name not in self.anchors:
                raise ParseError(f"строка {line.number}: ссылка на неизвестный якорь {name}")
            self._skip(indent)
            return self.anchors[name]
        if rest[0] == "!":
            self._skip(indent)
            return Opaque(rest)
        if rest[0] in "|>":
            self._skip(indent)
            return Opaque(rest)
        if rest[0] in "[{":
            return self._flow(self._gather(rest), line)
        if rest[0] in "\"'":
            text = rest
            value, tail = _quoted(text)
            while value is None:
                following = self._peek()
                if following is None or following.indent <= indent:
                    raise ParseError(f"строка {line.number}: кавычка не закрыта")
                text += " " + following.text
                self.index += 1
                value, tail = _quoted(text)
            if tail.strip():
                raise ParseError(f"строка {line.number}: текст после закрывающей кавычки")
            return value
        # Plain scalar: lines indented deeper continue the value.
        parts = [rest]
        while True:
            following = self._peek()
            if following is None or following.indent <= indent:
                break
            parts.append(following.text)
            self.index += 1
        return " ".join(parts)

    def _skip(self, indent: int) -> None:
        """Skip lines indented deeper than `indent` (block scalar or tagged value body)."""
        while True:
            following = self._peek()
            if following is None or following.indent <= indent:
                return
            self.index += 1

    def _gather(self, rest: str) -> str:
        """Join multi-line flow brackets into a single line.

        Closing brackets may sit at the key's own indent, so lines are consumed until
        brackets balance regardless of indent; unclosed brackets raise a parse error
        rather than being silently truncated.
        """
        text = rest
        while _depth(text) > 0:
            following = self._peek()
            if following is None:
                break
            text += " " + following.text
            self.index += 1
        return text

    def _flow(self, text: str, line: _Line):
        value, position = self._flow_value(text, 0, line)
        if text[position:].strip():
            raise ParseError(f"строка {line.number}: текст после закрывающей скобки")
        return value

    def _flow_value(self, text: str, index: int, line: _Line):
        index = _spaces(text, index)
        if index >= len(text):
            raise ParseError(f"строка {line.number}: скобка не закрыта")
        char = text[index]
        if char == "[":
            items = []
            index += 1
            while True:
                index = _spaces(text, index)
                if text[index:index + 1] == "]":
                    return items, index + 1
                item, index = self._flow_value(text, index, line)
                items.append(item)
                index = _spaces(text, index)
                if text[index:index + 1] == ",":
                    index += 1
                    continue
                if text[index:index + 1] == "]":
                    return items, index + 1
                raise ParseError(f"строка {line.number}: в списке ожидалась запятая")
        if char == "{":
            result = {}
            index += 1
            while True:
                index = _spaces(text, index)
                if text[index:index + 1] == "}":
                    return result, index + 1
                key, index = self._flow_value(text, index, line)
                index = _spaces(text, index)
                value = None
                if text[index:index + 1] == ":":
                    value, index = self._flow_value(text, index + 1, line)
                result[str(key)] = value
                index = _spaces(text, index)
                if text[index:index + 1] == ",":
                    index += 1
                    continue
                if text[index:index + 1] == "}":
                    return result, index + 1
                raise ParseError(f"строка {line.number}: в отображении ожидалась запятая")
        if char in "\"'":
            value, tail = _quoted(text[index:])
            if value is None:
                raise ParseError(f"строка {line.number}: кавычка не закрыта")
            return value, len(text) - len(tail)
        if char in "!&":
            # Tag or anchor with an inline value, e.g. `!reference [.a, rules]` or `&name [a,
            # b]`.
            end = index
            while end < len(text) and text[end] not in " \t,]}":
                end += 1
            mark = text[index:end]
            value, end = self._flow_value(text, end, line)
            if char == "&":
                self.anchors[mark[1:]] = value
                return value, end
            return Opaque(mark), end
        end = index
        while end < len(text) and text[end] not in ",]}":
            if text[end] == ":" and text[end + 1:end + 2] in (" ", ",", "]", "}", ""):
                break
            end += 1
        token = text[index:end].strip()
        if token.startswith("*"):
            if token[1:] not in self.anchors:
                raise ParseError(f"строка {line.number}: ссылка на неизвестный якорь {token[1:]}")
            return self.anchors[token[1:]], end
        return token, end


def _spaces(text: str, index: int) -> int:
    while index < len(text) and text[index] in " \t":
        index += 1
    return index


def _depth(text: str) -> int:
    """Count unmatched opening brackets outside quotes."""
    depth, quote, index = 0, "", 0
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\" and quote == "\"":
                index += 2
                continue
            if char == quote:
                quote = ""
        elif char in "\"'" and (index == 0 or text[index - 1] in " \t[{,"):
            quote = char
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
        index += 1
    return depth


def parse(text: str):
    """Parse YAML text into dicts, lists, and strings.

    A file can have two documents: a header (spec: inputs) and the main config after the ---
    separator. Returns the last document.
    """
    documents = [[]]
    for line in _logical_lines(text):
        if line.indent == 0 and (line.text == "---" or line.text.startswith("--- ")):
            if line.text != "---":
                raise ParseError(f"строка {line.number}: значение на строке разделителя ---")
            documents.append([])
            continue
        if line.indent == 0 and line.text == "...":
            continue
        documents[-1].append(line)
    documents = [lines for lines in documents if lines]
    if len(documents) > 2:
        raise ParseError(f"документов YAML в файле {len(documents)}, а ожидается не больше двух")
    return _Parser(documents[-1]).document() if documents else {}


# -- if conditions in MR pipelines ---------------------------------------------------------


@dataclass(frozen=True)
class Vague:
    """Variable value unknown to the check.

    defined: the variable is set and non-empty in an MR pipeline (MR IID, project path),
    only its value is unknown. Otherwise, it may be unset (e.g., project variables).
    """

    name: str
    defined: bool = False


def mr_variables(source: str = "", target: str = "", default_branch: str = "") -> dict:
    """MR pipeline variables known to the check: name -> value, or None if unset.

    Names absent from the dict are unknown, leaving conditions with them unevaluated. Empty
    source and target mean branch names are unspecified (set, unknown value).
    """
    known = {name: Vague(name, defined=True) for name in MR_DEFINED}
    known.update({name: None for name in MR_UNDEFINED})
    known["CI_PIPELINE_SOURCE"] = MR_EVENT

    def branch(name: str, value: str):
        known[name] = value if value else Vague(name, defined=True)

    branch("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME", source)
    branch("CI_COMMIT_REF_NAME", source)
    branch("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", target)
    if default_branch:
        known["CI_DEFAULT_BRANCH"] = default_branch
    return known


_EXPRESSION_TOKEN = re.compile(
    r"""\s*(?:
        (?P<var>\$[A-Za-z0-9_]+)
      | "(?P<dq>[^"]*)"
      | '(?P<sq>[^']*)'
      | /(?P<re>(?:\\.|[^/\\])+)/(?P<flags>[A-Za-z]*)
      | (?P<null>null)(?![A-Za-z0-9_])
      | (?P<op>==|!=|=~|!~|&&|\|\|)
      | (?P<paren>[()])
    )""",
    re.X,
)


class _Unsupported(ValueError):
    """Expression outside supported evaluation: condition remains a caveat."""


#: Quantified group containing a quantifier: (a+)+, (\w*)*, (x+){2,}.
_NESTED_QUANTIFIER = re.compile(r"\([^()]*[+*}][^()]*\)[+*{?]")


def _tokens(text: str) -> list:
    """Tokenize GitLab expression into variables, strings, regexes, null, and operators."""
    found, index = [], 0
    text = text.rstrip()
    while index < len(text):
        match = _EXPRESSION_TOKEN.match(text, index)
        if not match or match.end() == index:
            raise _Unsupported(f"не разобрано с \"{text[index:].strip()[:30]}\"")
        index = match.end()
        kind = match.lastgroup
        if kind == "flags":
            kind = "re"
        if kind in ("dq", "sq"):
            found.append(("str", match.group(kind)))
        elif kind == "var":
            found.append(("var", match.group("var")[1:]))
        elif kind == "re":
            found.append(("re", match.group("re"), match.group("flags") or ""))
        elif kind == "null":
            found.append(("null",))
        else:
            found.append((match.group(kind),))
    return found


class _Expression:
    """Recursive-descent parser: || binds looser than &&, && looser than comparisons, with parens.
    """

    def __init__(self, tokens: list):
        self.tokens = tokens
        self.index = 0

    def _peek(self) -> str:
        return self.tokens[self.index][0] if self.index < len(self.tokens) else ""

    def parse(self):
        node = self._or()
        if self.index != len(self.tokens):
            raise _Unsupported("лишнее после конца выражения")
        return node

    def _or(self):
        node = self._and()
        while self._peek() == "||":
            self.index += 1
            node = ("||", node, self._and())
        return node

    def _and(self):
        node = self._compare()
        while self._peek() == "&&":
            self.index += 1
            node = ("&&", node, self._compare())
        return node

    def _compare(self):
        node = self._operand()
        if self._peek() in ("==", "!=", "=~", "!~"):
            operation = self.tokens[self.index][0]
            self.index += 1
            node = (operation, node, self._operand())
            if self._peek() in ("==", "!=", "=~", "!~"):
                raise _Unsupported("сравнения подряд без скобок")
        return node

    def _operand(self):
        kind = self._peek()
        if kind == "(":
            self.index += 1
            node = self._or()
            if self._peek() != ")":
                raise _Unsupported("скобка не закрыта")
            self.index += 1
            return node
        if kind in ("var", "str", "re", "null"):
            token = self.tokens[self.index]
            self.index += 1
            return token
        raise _Unsupported("ожидалось значение" + (f", а стоит {kind}" if kind else ""))


def _value(node, variables: dict):
    """Operand value: str, None (unset or null), or Vague."""
    if node[0] == "str":
        return node[1]
    if node[0] == "null":
        return None
    if node[0] == "var":
        return variables[node[1]] if node[1] in variables else Vague(node[1])
    raise _Unsupported("регулярное выражение вне сравнения =~")


def _vague_words(value: Vague) -> str:
    return (
        f"значение ${value.name} в конвейере MR инструменту не известно" if value.defined
        else f"переменная ${value.name} инструменту не известна"
    )


def _compare(operation: str, left, right, variables: dict) -> tuple:
    """Comparison result: (True/False/None, reason if unevaluated)."""
    if operation in ("=~", "!~"):
        if right[0] != "re":
            raise _Unsupported("справа от =~ не регулярное выражение")
        text = _value(left, variables)
        if isinstance(text, Vague):
            return None, _vague_words(text)
        if _NESTED_QUANTIFIER.search(right[1]):
            # GitLab evaluates =~ on RE2 in linear time, while Python's re backtracks
            # exponentially on nested quantifiers; leave such expressions as caveats.
            raise _Unsupported(f"регулярное выражение /{right[1]}/ с вложенными кванторами")
        flags = 0
        for flag in right[2]:
            if flag not in "ims":
                raise _Unsupported(f"флаг регулярного выражения {flag}")
            flags |= {"i": re.I, "m": re.M, "s": re.S}[flag]
        try:
            pattern = re.compile(right[1], flags)
        except re.error as error:
            raise _Unsupported(f"регулярное выражение /{right[1]}/ ({error})") from None
        # GitLab matches anywhere in the string, treating an unset variable as empty.
        hit = bool(pattern.search("" if text is None else text))
        return (hit if operation == "=~" else not hit), ""
    first, second = _value(left, variables), _value(right, variables)
    equal, doubt = None, ""
    vague = [value for value in (first, second) if isinstance(value, Vague)]
    if not vague:
        equal = first == second
    elif len(vague) == 1:
        other = second if vague[0] is first else first
        # A defined non-empty variable equals neither an unset variable nor an empty string.
        if vague[0].defined and other in (None, ""):
            equal = False
        else:
            doubt = _vague_words(vague[0])
    else:
        doubt = _vague_words(vague[0])
    if equal is None:
        return None, doubt
    return (equal if operation == "==" else not equal), ""


def _truth(node, variables: dict) -> tuple:
    """Evaluate expression node using three-valued logic: (True/False/None, reason if None)."""
    kind = node[0]
    if kind in ("&&", "||"):
        left, why_left = _truth(node[1], variables)
        decisive = kind == "||"
        if left is decisive:
            return decisive, ""
        right, why_right = _truth(node[2], variables)
        if right is decisive:
            return decisive, ""
        if left is None or right is None:
            return None, why_left or why_right
        return not decisive, ""
    try:
        if kind in ("==", "!=", "=~", "!~"):
            return _compare(kind, node[1], node[2], variables)
        value = _value(node, variables)
    except _Unsupported as error:
        # An unknown subexpression only taints itself: "$CI_COMMIT_BRANCH && ..." is False in an
        # MR pipeline regardless of the right-hand side.
        return None, f"выражение не вычислено: {error}"
    if isinstance(value, Vague):
        return (True, "") if value.defined else (None, _vague_words(value))
    # A bare variable is truthy when set and non-empty.
    return bool(value), ""


def evaluate(condition, variables: dict | None = None) -> tuple:
    """Evaluate a rule's if condition in an MR pipeline: (True/False/None, reason if None).

    Supports GitLab syntax: $NAME variables, quoted strings, null, ==, !=, =~, and !~ with
    /.../ regexes (i, m, s flags), && binding tighter than ||, and parens. Uses
    mr_variables: an unknown variable yields None unless another branch decides it (e.g.,
    "$X && $CI_COMMIT_BRANCH" is False in an MR pipeline for any $X).
    """
    variables = mr_variables() if variables is None else variables
    if isinstance(condition, Opaque):
        return None, f"условие задано тегом {condition.text.split()[0]}"
    if not isinstance(condition, str):
        return None, "условие не строка"
    try:
        tokens = _tokens(condition)
        if not tokens:
            return None, "условие пусто"
        return _truth(_Expression(tokens).parse(), variables)
    except _Unsupported as error:
        return None, f"выражение не вычислено: {error}"


# -- changes patterns ----------------------------------------------------------------------


@dataclass
class Rule:
    """Job rule as seen by the check: MR pipeline condition and changes patterns.

    truth: if condition is True or unevaluated (None); rules with False never match in MR
    pipelines and are omitted. doubt: reason if unevaluated. patterns: changes patterns
    without variables, or None if the rule has no changes. vague: unsupported changes
    clauses (variable patterns, compare_to). exists: exists condition not resolved,
    exists_doubt: reason; exists_met: exists is True (a HEAD file matches a pattern). Rules
    with False exists never match and are omitted.
    """

    job: str
    condition: str = ""
    truth: object = True
    doubt: str = ""
    never: bool = False
    exists: bool = False
    patterns: object = None
    vague: bool = False
    exists_doubt: str = ""
    exists_met: bool = False


@dataclass
class Rules:
    """Job changes patterns and aspects not verified by parsing.

    patterns: [{"job", "pattern", "if"}] for rules that may match in an MR pipeline. plans:
    [(job, [Rule])] in evaluation order for demand traversal. unchecked: human- readable
    caveats (include, workflow, rules without changes) that do not invalidate the check.
    incomplete: jobs whose rules failed to parse, making a "no files matched" result
    unreliable. workflow: workflow_decision result for MR pipeline creation, or None.
    """

    patterns: list = field(default_factory=list)
    unchecked: list = field(default_factory=list)
    incomplete: list = field(default_factory=list)
    plans: list = field(default_factory=list)
    workflow: object = None

    @property
    def jobs(self) -> list:
        found = []
        for item in self.patterns:
            if item["job"] not in found:
                found.append(item["job"])
        return found


def _flatten(items, depth: int = 0) -> list:
    """Flatten nested rule lists, matching GitLab's !reference flattening."""
    flat = []
    for item in items:
        if isinstance(item, list) and depth < 10:
            flat.extend(_flatten(item, depth + 1))
        else:
            flat.append(item)
    return flat


def _job_rules(name: str, body, config: dict, depth: int = 0) -> tuple:
    """Resolve job rules across extends: (rule list or None, reason if unreadable)."""
    if depth > EXTENDS_DEPTH:
        return None, "extends глубже 11 уровней"
    if isinstance(body, Opaque):
        return None, f"задание задано тегом {body.text.split()[0]}"
    if not isinstance(body, dict):
        return None, "задание не отображение"
    if "rules" in body:
        rules = body["rules"]
        if isinstance(rules, Opaque):
            return None, f"rules заданы тегом {rules.text.split()[0]}"
        if not isinstance(rules, list):
            return None, "rules не список"
        flat = _flatten(rules)
        for rule in flat:
            if isinstance(rule, Opaque):
                return None, f"правило задано тегом {rule.text.split()[0]}"
            if not isinstance(rule, dict):
                return None, "правило не отображение"
        return flat, ""
    extends = body.get("extends")
    if not extends:
        return None, ""
    parents = [extends] if isinstance(extends, str) else extends
    if not isinstance(parents, list) or not all(isinstance(item, str) for item in parents):
        return None, "extends не имя и не список имен"
    # With multiple parents, the last wins: rules are arrays and replace rather than merge.
    for parent in reversed(parents):
        if parent not in config:
            return None, f"шаблон {parent} из extends не в этом файле"
        rules, why = _job_rules(parent, config[parent], config, depth + 1)
        if why:
            return None, why
        if rules is not None:
            return rules, ""
    return None, ""


def _paths(changes) -> tuple:
    """Rule changes patterns: (patterns, compare_to flag, reason if unreadable)."""
    compare = ""
    items = changes
    if isinstance(changes, dict):
        items = changes.get("paths")
        compare = str(changes.get("compare_to") or "")
    if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
        return [], compare, "changes не список строк"
    return items, compare, ""


@dataclass
class Facts:
    """HEAD state known to the check besides variables: MR files and HEAD tree files.

    files: MR changed files as GitLab computes them for changes; None leaves workflow/
    include changes unevaluated. tree: zero-arg callable returning (head_files, reason) for
    exists, evaluated lazily once if an exists rule is encountered; None if unknown.
    """

    files: object = None
    tree: object = None
    cached: object = field(default=None, repr=False)

    def head_files(self) -> tuple:
        """HEAD tree files: (paths, failure reason); paths is None if unreadable."""
        if self.tree is None:
            return None, "файлы головы сверке не известны"
        if self.cached is None:
            self.cached = self.tree()
        return self.cached


def _patterns_of(value, what: str) -> tuple:
    """Normalize changes or exists into a pattern list: (patterns, reason if unsupported)."""
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
        return [], f"{what} не список строк"
    if any("$" in item for item in items):
        return [], f"шаблоны {what} с переменными инструмент не раскрывает"
    return items, ""


def exists_truth(exists, facts: Facts | None) -> tuple:
    """Evaluate a rule's exists condition: (True/False/None, reason if unresolved).

    True when any HEAD commit file matches a pattern using GitLab's File.fnmatch? semantics.
    Cross-project/cross-ref (exists: project, ref) and variable patterns remain unresolved.
    """
    paths = exists
    if isinstance(exists, dict):
        if exists.get("project") or exists.get("ref"):
            return None, "exists в другом проекте или по другой ссылке инструмент не проверял"
        paths = exists.get("paths")
    patterns, why = _patterns_of(paths, "exists")
    if why:
        return None, why
    files, error = facts.head_files() if facts is not None else (None, "")
    if files is None or error:
        return None, (
            f"условие exists правила инструмент не проверял (файлы головы не прочитаны: {error})"
            if error else "условие exists правила инструмент не проверял"
        )
    for pattern in patterns:
        regex = compile_pattern(pattern.lstrip("/"))
        if any(regex.match(path) for path in files):
            return True, ""
    return False, ""


def changes_truth(changes, facts: Facts | None) -> tuple:
    """Evaluate a workflow or include rule's changes condition: (True/False/None, reason).

    True when an MR file matches a pattern. Rules using compare_to diff against another ref,
    so MR files alone cannot resolve them.
    """
    if facts is None or facts.files is None:
        return None, "условие changes правила инструмент не проверял"
    items, compare, why = _paths(changes)
    if why:
        return None, why
    if compare:
        return None, f"changes с compare_to ({compare}) инструмент не сверял"
    patterns, why = _patterns_of(items, "changes")
    if why:
        return None, why
    for pattern in patterns:
        regex = compile_pattern(pattern)
        if any(regex.match(path) for path in facts.files):
            return True, ""
    return False, ""


def rule_truth(rule: dict, variables: dict, facts: Facts | None) -> tuple:
    """Check if a workflow or include rule matches in an MR pipeline: (True/False/None, reason).

    All clauses (if, changes, exists) must be True; a single False resolves to False even if
    other clauses are unevaluated.
    """
    truth, doubt = (True, "") if "if" not in rule else evaluate(rule.get("if"), variables)
    if truth is False:
        return False, ""
    doubts = [doubt] if truth is None else []
    for key, check in (("changes", changes_truth), ("exists", exists_truth)):
        if key not in rule:
            continue
        part, why = check(rule[key], facts)
        if part is False:
            return False, ""
        if part is None:
            doubts.append(why)
    return (None, "; ".join(doubts)) if doubts else (True, "")


def _rule_words(rule: dict) -> str:
    """Format a workflow rule summary for reporting: if, changes, exists, when."""
    parts = []
    if "if" in rule:
        condition = rule.get("if")
        parts.append(f"if: {condition}" if isinstance(condition, str) else "if")
    parts.extend(key for key in ("changes", "exists") if key in rule)
    when = str(rule.get("when") or "").strip()
    if when:
        parts.append(f"when: {when}")
    return ", ".join(parts) or "правило без условий"


def first_rule(rules, variables: dict, facts: Facts | None = None) -> tuple:
    """Evaluate workflow or include rules in order: (True/False/None, details).

    Follows GitLab's first-match order: when: never yields False, others yield True, and
    falling through yields False. Unresolved rules branch traversal continues; the outcome
    is known only if all paths agree. Details name the deciding or unresolved rules.
    """
    if isinstance(rules, Opaque) or not isinstance(rules, list):
        return None, "rules не список"
    outcomes, doubts, decided = set(), [], ""
    for rule in _flatten(rules):
        if not isinstance(rule, dict):
            return None, "правило не отображение"
        truth, doubt = rule_truth(rule, variables, facts)
        if truth is False:
            continue
        outcomes.add(str(rule.get("when") or "").strip() != "never")
        if truth is None:
            doubts.append(f"{_rule_words(rule)} – {doubt}")
            continue
        decided = _rule_words(rule)
        break
    else:
        # With no matching rule, GitLab defaults to False: no pipeline is created and no file is
        # included.
        outcomes.add(False)
        decided = "ни одно правило не сработало"
    if len(outcomes) == 1:
        return outcomes.pop(), decided
    return None, "; ".join(doubts)


def workflow_decision(config, variables: dict | None = None, facts: Facts | None = None):
    """Determine if workflow rules create an MR pipeline: {"creates", "rule" | "doubt"}, or None.

    Follows GitLab's first_rule order: when: never or no match does not create a pipeline.
    creates is None when unresolved; doubt names the undecided rules.
    """
    workflow = config.get("workflow") if isinstance(config, dict) else None
    if not isinstance(workflow, dict) or "rules" not in workflow:
        return None
    variables = mr_variables() if variables is None else variables
    creates, words = first_rule(workflow.get("rules"), variables, facts)
    if creates is None:
        return {"creates": None, "doubt": words}
    return {"creates": creates, "rule": words}


def changes_rules(config, variables: dict | None = None, facts: Facts | None = None) -> Rules:
    """Collect changes patterns for all jobs, ordered rules, and caveats.

    Evaluates if conditions for MR pipelines (via evaluate with variables, defaulting to
    mr_variables()); rules with False are omitted. Rules with when: never add no patterns
    but remain in plans (demands) to exclude the job if matched first. With facts, exists
    checks HEAD files and workflow rules decide pipeline creation (workflow_decision).
    """
    if not isinstance(config, dict):
        raise ParseError("верхний уровень файла – не отображение ключей")
    variables = mr_variables() if variables is None else variables
    found = Rules()
    if "include" in config:
        found.unchecked.append("include (подключаемые файлы не читались)")
    found.workflow = workflow_decision(config, variables, facts)
    if found.workflow is not None and found.workflow["creates"] is None:
        found.unchecked.append(
            f"workflow (правила создания конвейера инструмент не решил: {found.workflow['doubt']})"
        )
    conditional, unconditional, bare, legacy, compared, templated = [], [], [], [], [], []
    for name, body in config.items():
        if name in KEYWORDS or str(name).startswith("."):
            continue
        rules, why = _job_rules(name, body, config)
        if why:
            found.incomplete.append(f"{name}: {why}")
            continue
        if rules is None:
            if isinstance(body, dict) and ("only" in body or "except" in body):
                legacy.append(name)
            else:
                bare.append(name)
            continue
        plan = []
        for rule in rules:
            condition = rule.get("if")
            truth, doubt = (True, "") if condition is None else evaluate(condition, variables)
            if truth is False:
                continue
            # Check exists against HEAD files: False drops the rule just like a False if, while
            # unresolved remains a rule caveat.
            met, why = (None, "") if "exists" not in rule else exists_truth(rule["exists"], facts)
            if met is False:
                continue
            never = str(rule.get("when") or "").strip() == "never"
            item = Rule(
                job=name,
                condition="" if condition is None else str(condition),
                truth=truth,
                doubt=doubt,
                never=never,
                exists="exists" in rule and met is None,
                exists_doubt=why,
                exists_met=met is True,
            )
            plan.append(item)
            changes = rule.get("changes")
            if changes is None:
                if not never:
                    target = (
                        conditional if (condition is not None or item.exists) else unconditional
                    )
                    if name not in target:
                        target.append(name)
                if truth is True and not item.exists:
                    # Rule matches in every MR pipeline: subsequent rules are unreachable.
                    break
                continue
            patterns, compare, why = _paths(changes)
            if why:
                found.incomplete.append(f"{name}: {why}")
                break
            item.patterns = []
            if compare:
                # Files are diffed against another ref rather than the MR target branch, so MR
                # files prove nothing either way.
                item.vague = True
                if not never:
                    compared.append(f"{name} ({compare})")
                continue
            for pattern in patterns:
                if "$" in pattern:
                    item.vague = True
                    if not never:
                        templated.append(f"{name}: {pattern}")
                    continue
                item.patterns.append(pattern)
                if not never:
                    found.patterns.append({"job": name, "pattern": pattern, "if": item.condition})
        found.plans.append((name, plan))
    for words, names in (
        ("rules с if без changes", conditional),
        ("правила без условий", unconditional),
        ("задания без rules", bare),
        ("only/except", legacy),
        ("changes с compare_to", compared),
        ("шаблоны с переменными", templated),
    ):
        if names:
            found.unchecked.append(f"{words} ({_names(names)})")
    return found


def _names(names: list, limit: int = 3) -> str:
    """Format job list for a caveat: first limit items and remaining count."""
    shown = ", ".join(names[:limit])
    return shown + (f" и еще {len(names) - limit}" if len(names) > limit else "")


# -- path pattern matching -----------------------------------------------------------------


def _expand(pattern: str, budget: list) -> list:
    """Expand brace alternations in pattern: "*.{md,txt}" -> "*.md", "*.txt"."""
    depth, start, index = 0, -1, 0
    while index < len(pattern):
        char = pattern[index]
        if char == "\\":
            index += 2
            continue
        if char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}" and depth:
            depth -= 1
            if depth == 0:
                variants = []
                for choice in _split_choices(pattern[start + 1:index]):
                    variants.extend(_expand(pattern[:start] + choice + pattern[index + 1:], budget))
                    if len(variants) > BRACE_LIMIT or budget[0] <= 0:
                        raise ParseError(f"шаблон \"{pattern}\" дает больше {BRACE_LIMIT} вариантов")
                budget[0] -= len(variants)
                return variants
        index += 1
    return [pattern]


def _split_choices(inner: str) -> list:
    """Split top-level comma-separated alternatives inside braces."""
    choices, depth, start, index = [], 0, 0, 0
    while index < len(inner):
        char = inner[index]
        if char == "\\":
            index += 2
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
        elif char == "," and depth == 0:
            choices.append(inner[start:index])
            start = index + 1
        index += 1
    choices.append(inner[start:])
    return choices


def _class_end(pattern: str, index: int) -> int:
    """Find end index of character class [...] starting at index, or -1 if unclosed."""
    position = index + 1
    if pattern[position:position + 1] in ("!", "^"):
        position += 1
    if pattern[position:position + 1] == "]":
        position += 1
    end = pattern.find("]", position)
    return end


def _regex(pattern: str) -> str:
    """Convert a brace-free pattern to a regular expression.

    Matches GitLab's File.fnmatch? with FNM_PATHNAME, FNM_DOTMATCH, and FNM_EXTGLOB.
    * and ? do not cross "/", standalone "**/" matches zero or more directories, and
    "**" elsewhere acts like "*". Leading dots are matched by wildcards.
    """
    out = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "\\" and index + 1 < len(pattern):
            out.append(re.escape(pattern[index + 1]))
            index += 2
            continue
        if char == "*":
            end = index
            while end < len(pattern) and pattern[end] == "*":
                end += 1
            whole = index == 0 or pattern[index - 1] == "/"
            if end - index >= 2 and whole and pattern[end:end + 1] == "/":
                out.append("(?:[^/]*/)*")
                index = end + 1
                continue
            out.append("[^/]*")
            index = end
            continue
        if char == "?":
            out.append("[^/]")
            index += 1
            continue
        if char == "[":
            end = _class_end(pattern, index)
            if end > index:
                body = pattern[index + 1:end]
                negate = body[:1] in ("!", "^")
                if negate:
                    body = body[1:]
                escaped = "".join("\\" + one if one in "\\^[]" else one for one in body)
                out.append(("[^/" if negate else "(?!/)[") + escaped + "]")
                index = end + 1
                continue
        out.append(re.escape(char))
        index += 1
    return "".join(out)


def compile_pattern(pattern: str):
    """Compile a changes pattern into a regex matching full file paths."""
    variants = _expand(pattern, [BRACE_LIMIT])
    return re.compile("(?:" + "|".join(_regex(one) for one in variants) + r")\Z")


def matches(patterns: list, files: list) -> list:
    """Match files against patterns: [{"file", "job", "pattern", "if"}] in job order."""
    found = []
    for item in patterns:
        regex = compile_pattern(item["pattern"])
        for path in files:
            if regex.match(path):
                found.append({"file": path, **item})
    return found


def _rule_doubt(rule: Rule) -> str:
    """Explain why a matched rule is uncertain: unevaluated if, exists, or changes."""
    if rule.truth is None:
        return f"условие правила if: {rule.condition} инструмент не вычислил ({rule.doubt})"
    if rule.exists:
        return rule.exists_doubt or "условие exists правила инструмент не проверял"
    return "changes правила с переменными или compare_to инструмент не сверял"


def demands(rules: Rules, files: list) -> list:
    """Why HEAD requires a pipeline: jobs that run in an MR pipeline.

    Job rules are evaluated in GitLab's order (first match of condition, changes, and
    exists; when: never excludes the job), while unresolved rules may or may not trigger and
    turn subsequent matches uncertain. Rejections occur when an MR file matches a rule's
    changes pattern ({"file", "job", "pattern", "if", "certain"}, with doubt explaining
    uncertainty from unresolved conditions or prior never rules) or when a job
    unconditionally runs in the MR pipeline without changes ({"file": "", "job", "pattern":
    "", "if", "certain": True, "always": True}; uncertain runs without changes stay caveats
    in changes_rules). If workflow rules prevent creating an MR pipeline (rules.workflow
    with creates=False), all rejections are cleared; unresolved workflow rules mark every
    rejection as uncertain and are listed on it.
    """
    workflow = rules.workflow or {}
    if workflow.get("creates") is False:
        return []
    compiled = {}

    def hits(rule: Rule) -> list:
        found = []
        for pattern in rule.patterns or []:
            if pattern not in compiled:
                compiled[pattern] = compile_pattern(pattern)
            found.extend((path, pattern) for path in files if compiled[pattern].match(path))
        return found

    found = []
    for job, plan in rules.plans:
        # Unresolved never rule: anything after it may still skip the job.
        excluded_maybe = ""
        for rule in plan:
            touched = hits(rule) if rule.patterns is not None else []
            if rule.patterns is None:
                changed = True
            elif touched:
                changed = True
            else:
                changed = None if rule.vague else False
            if changed is False:
                continue
            sure = rule.truth is True and changed is True and not rule.exists
            if rule.never:
                if sure:
                    break
                excluded_maybe = excluded_maybe or (
                    "раньше в rules задания стоит when: never, которое инструмент не решил: "
                    + _rule_doubt(rule)
                )
                continue
            certain = sure and not excluded_maybe
            doubt = "" if certain else (_rule_doubt(rule) if not sure else excluded_maybe)
            for path, pattern in touched:
                item = {"file": path, "job": job, "pattern": pattern, "if": rule.condition,
                        "certain": certain}
                if doubt:
                    item["doubt"] = doubt
                found.append(item)
            if rule.patterns is None and certain:
                item = {"file": "", "job": job, "pattern": "", "if": rule.condition,
                        "certain": True, "always": True}
                if rule.exists_met:
                    item["exists"] = True
                found.append(item)
            if sure:
                break
    if workflow and workflow.get("creates") is None:
        doubt = f"правила workflow инструмент не решил ({workflow.get('doubt')})"
        for item in found:
            item["certain"] = False
            item["doubt"] = f"{item['doubt']}; {doubt}" if item.get("doubt") else doubt
    return found


# -- HEAD configuration: ci_config_path and include ------------------------------------------


class LoadError(ValueError):
    """Cannot read HEAD CI configuration: file missing, git failed, or path outside repository."""


def config_location(value) -> tuple:
    """CI config path in the repository from project ci_config_path: (path, error_message).

    Defaults to .gitlab-ci.yml when empty; external project paths
    ("path@group/project[:branch]") and URLs (https://...) are not in the HEAD repository
    and return an explanatory error.
    """
    text = str(value or "").strip()
    if not text:
        return CONFIG, ""
    if re.match(r"(?i)https?://", text):
        return "", f"конфигурация CI проекта лежит по адресу {text} (ci_config_path), а не в репозитории"
    if "@" in text:
        return "", f"конфигурация CI проекта лежит в другом проекте ({text}, ci_config_path)"
    return text.lstrip("/"), ""


@dataclass
class Loaded:
    """HEAD CI configuration merged with included local files (include: local).

    files lists read files in order (main and included); unchecked holds caveats (external
    project, URL, GitLab template, or unresolved conditional includes); incomplete indicates
    an included file could not be read.
    """

    config: dict
    files: list = field(default_factory=list)
    unchecked: list = field(default_factory=list)
    incomplete: list = field(default_factory=list)


def _deep_merge(base: dict, extra: dict) -> dict:
    """GitLab-style deep_merge: mappings merge recursively by key; everything else is replaced."""
    result = dict(base)
    for key, value in extra.items():
        if isinstance(result.get(key), dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _wildcard(path: str):
    """Compile a wildcard include: local path into a GitLab-style regex.

    "**" matches any characters including "/", "*" matches any except "/"; matches the full
    path.
    """
    parts = []
    for index, piece in enumerate(path.split("**")):
        if index:
            parts.append(".*?")
        parts.append("[^/]*?".join(re.escape(chunk) for chunk in piece.split("*")))
    return re.compile("".join(parts) + r"\Z")


def _include_decision(rules, variables: dict, facts: Facts | None = None) -> tuple:
    """Check whether an include with rules applies in an MR pipeline: (True/False/None, reason).

    Evaluates in GitLab order (first_rule), matching changes against MR files and exists
    against HEAD files (facts); missing facts leave the rule unresolved.
    """
    decision, words = first_rule(rules, variables, facts)
    return decision, ("" if decision is not None else words)


def _head_tree(repo, head: str):
    """Read HEAD file list for Facts.tree using a single git ls-tree per check."""
    return lambda: vcs.tree_files(repo, head)


class _Loader:
    """Read HEAD configuration together with include: local files via git show."""

    def __init__(self, repo, head: str, variables: dict, facts: Facts | None = None):
        self.repo = repo
        self.head = head
        self.short = head[:8]
        self.variables = variables
        self.loaded = Loaded({})
        # HEAD files are read once per check via git ls-tree for both include wildcard expansion
        # and rule exists checks.
        self.facts = facts if facts is not None else Facts(tree=_head_tree(repo, head))

    def _paths(self, pattern: str) -> list:
        """HEAD files matching a wildcard path, in order."""
        tree, error = self.facts.head_files()
        if error or tree is None:
            raise LoadError(f"файлы головы {self.short} не прочитаны: {error}")
        regex = _wildcard(pattern)
        return [path for path in tree if regex.match(path)]

    def _caveat(self, words: str) -> None:
        if words not in self.loaded.unchecked:
            self.loaded.unchecked.append(words)

    def _entries(self, value, source: str) -> list:
        """Resolve include: local paths in order; record other include types as caveats."""
        items = value if isinstance(value, list) else [value]
        found = []
        for entry in items:
            if isinstance(entry, str):
                if re.match(r"(?i)https?://", entry.strip()):
                    self._caveat(f"include remote ({entry.strip()})")
                else:
                    found.append(entry.strip())
                continue
            if not isinstance(entry, dict):
                self.loaded.incomplete.append(f"include в {source}: запись не строка и не отображение")
                continue
            if "local" not in entry:
                kind = next(
                    (name for name in ("project", "remote", "template", "component") if name in entry),
                    "",
                )
                what = entry.get(kind) if kind else ""
                if kind == "project" and entry.get("file"):
                    files = entry["file"] if isinstance(entry["file"], list) else [entry["file"]]
                    what = f"{what}: {', '.join(str(one) for one in files)}"
                self._caveat(f"include {kind or 'неизвестного вида'} ({what or source})")
                continue
            local = str(entry.get("local") or "").strip()
            if not local:
                self.loaded.incomplete.append(f"include в {source}: local без пути")
                continue
            if "rules" in entry:
                decision, doubt = _include_decision(entry["rules"], self.variables, self.facts)
                if decision is False:
                    continue
                if decision is None:
                    self._caveat(f"include local с rules, которые инструмент не решил ({local}: {doubt})")
                    continue
            found.append(local)
        return found

    def resolve(self, path: str, depth: int = 0) -> dict:
        """Load HEAD file at path with its includes: included files first, then overlaid by path
        itself.
        """
        text, error = vcs.file_at(self.repo, self.head, path)
        if error:
            raise LoadError(f"{path} не прочитан: {error}")
        if text is None:
            raise LoadError(f"у головы {self.short} нет {path}")
        try:
            data = parse(text)
        except ParseError as error:
            raise ParseError(f"{path}: {error}") from None
        if not isinstance(data, dict):
            raise ParseError(f"{path}: верхний уровень файла – не отображение ключей")
        self.loaded.files.append(path)
        merged = {}
        if "include" in data:
            for local in self._entries(data["include"], path):
                targets = [local.lstrip("/")]
                if "*" in local:
                    targets = self._paths(local.lstrip("/"))
                    if not targets:
                        self.loaded.incomplete.append(f"include {local}: файлов под путем у головы нет")
                        continue
                for target in targets:
                    if target in self.loaded.files:
                        continue
                    if not target.lower().endswith((".yml", ".yaml")):
                        # GitLab only includes .yml and .yaml files; any other extension is a
                        # configuration error.
                        self.loaded.incomplete.append(f"include {target}: не .yml и не .yaml")
                        continue
                    if depth + 1 > INCLUDE_DEPTH or len(self.loaded.files) >= INCLUDE_LIMIT:
                        self.loaded.incomplete.append(
                            f"include {target}: больше {INCLUDE_LIMIT} файлов или глубже "
                            f"{INCLUDE_DEPTH} уровней"
                        )
                        continue
                    try:
                        merged = _deep_merge(merged, self.resolve(target, depth + 1))
                    except LoadError as missing:
                        self.loaded.incomplete.append(f"include {target}: {missing}")
        body = {key: value for key, value in data.items() if key != "include"}
        return _deep_merge(merged, body)


def load(repo, head: str, path: str = CONFIG, variables: dict | None = None,
         facts: Facts | None = None) -> Loaded:
    """Load HEAD CI configuration with include: local files.

    Included files (and nested includes) are read from HEAD via git show, expanded against
    HEAD files for wildcards, and merged in GitLab order (included files in order, then the
    including file on top). Conditional includes with rules evaluate if, changes against MR
    files (facts.files), and exists against HEAD files, recording unresolved rules as
    caveats. External files, URLs, GitLab templates, and components remain caveats,
    unreadable local includes mark the result incomplete, and a missing/unreadable or
    unparseable main file raises LoadError or ParseError.
    """
    variables = mr_variables() if variables is None else variables
    loader = _Loader(repo, head, variables, facts)
    loader.loaded.config = loader.resolve(path)
    return loader.loaded


# -- MR HEAD check --------------------------------------------------------------------------


def _unchecked(reason: str, **extra) -> dict:
    return {"checked": False, "reason": reason, **extra}


def check(repo, head: str, target: str, *, source: str = "", ci_config_path=None,
          ci_config_error: str = "", default_branch: str = "") -> dict:
    """Check whether MR files match job changes patterns and return a verification report.

    MR files are diffed from the merge base of HEAD and origin/<target> to HEAD (keeping
    both paths for renames), while CI config and include: local files are loaded from HEAD
    using project ci_config_path (config_location; defaults to .gitlab-ci.yml, with
    ci_config_error added to caveats if project metadata fails). Conditions (if) evaluate
    for an MR pipeline from source to target (mr_variables), with changes matched against MR
    files and exists against HEAD files (Facts); workflow_decision suppresses rejections
    when workflow rules block MR pipelines. matches holds matched files and mandatory MR
    jobs (demands); checked is True when all rules were parsed (even with unchecked caveats)
    and False with reason if HEAD, config, or parsing failed, and only MR pipelines are
    checked (branch push changes compare against the prior push rather than target).
    """
    short = (head or "")[:8]
    target_ref = f"refs/remotes/origin/{target}"
    if not head:
        return _unchecked("голова ветки неизвестна")
    if not vcs.is_repo(repo):
        return _unchecked(f"каталог {repo} не рабочее дерево git")
    if not vcs.commit_exists(repo, head):
        return _unchecked(f"коммита {short} в каталоге {repo} нет – сделайте git fetch origin")
    if not vcs.commit_exists(repo, target_ref):
        return _unchecked(f"в каталоге нет {target_ref} – сделайте git fetch origin")
    base = vcs.merge_base(repo, target_ref, head)
    if not base:
        return _unchecked(f"общий предок {target_ref} и {short} не найден")
    files, error = vcs.diff_files(repo, base, head, renames=False)
    if error:
        return _unchecked(f"файлы MR не прочитаны: {error}")
    caveats = []
    if ci_config_path is None:
        path = CONFIG
        if ci_config_error:
            caveats.append(f"ci_config_path проекта (не прочитан: {ci_config_error}; сверен {CONFIG})")
    else:
        path, error = config_location(ci_config_path)
        if error:
            return _unchecked(error)
    variables = mr_variables(source=source, target=target, default_branch=default_branch)
    report = {
        "config": f"{path} головы {short}",
        "files": files[:FILES_SHOWN],
        "files-total": len(files),
    }
    facts = Facts(files=files, tree=_head_tree(repo, head))
    try:
        loaded = load(repo, head, path, variables, facts)
    except LoadError as error:
        return _unchecked(str(error))
    except ParseError as error:
        return _unchecked(f"конфигурация CI головы {short} не разобрана: {error}", **report)
    if len(loaded.files) > 1:
        report["includes"] = loaded.files[1:]
    try:
        rules = changes_rules(loaded.config, variables, facts)
        found = demands(rules, files)
    except ParseError as error:
        return _unchecked(f"{path} головы {short} не разобран: {error}", **report)
    if rules.workflow is not None:
        report["workflow"] = rules.workflow
    # List guaranteed MR pipeline triggers first; uncertain rule matches are guesses and should
    # not take priority.
    found.sort(key=lambda item: 0 if item.get("certain") else 1)
    unchecked = caveats + loaded.unchecked + rules.unchecked
    report.update({
        "checked": not (rules.incomplete or loaded.incomplete),
        "jobs": rules.jobs,
        "patterns": len(rules.patterns),
        "matches": found[:MATCHES_SHOWN],
        "matches-total": len(found),
    })
    if unchecked:
        report["unchecked"] = unchecked
    reasons = []
    if loaded.incomplete:
        reasons.append("подключаемые файлы не прочитаны: " + "; ".join(loaded.incomplete))
    if rules.incomplete:
        reasons.append("правила заданий не прочитаны: " + "; ".join(rules.incomplete))
    if reasons:
        report["reason"] = "; ".join(reasons)
    return report


def demand_words(report: dict) -> str:
    """Human-readable reason why a pipeline is required; empty if no MR files match any patterns.
    """
    found = (report or {}).get("matches") or []
    if not found:
        return ""
    first = found[0]
    condition = first.get("if") or ""
    if first.get("always"):
        parts = [f"if: {condition}"] if condition else []
        if first.get("exists"):
            parts.append("exists – файл у головы есть")
        rule = ("правило " + ", ".join(parts)) if parts else "правило без условий"
        doubt = first.get("doubt") or ""
        words = (
            f"конвейер должен быть: задание {first['job']} идет в каждом конвейере MR ({rule}"
            + (f"; {doubt}" if doubt else "") + ")"
        )
    else:
        words = (
            f"конвейер должен быть: файл {first['file']} попадает под changes задания "
            f"{first['job']} (шаблон \"{first['pattern']}\""
        )
        doubt = first.get("doubt") or ""
        if condition and "certain" not in first:
            # Direct match entry from matches(), without rule traversal; condition is formatted
            # here.
            truth, why = evaluate(condition)
            if truth is None:
                doubt = f"условие правила if: {condition} инструмент не вычислил ({why})"
            elif truth is False:
                doubt = f"условие правила if: {condition} в конвейере MR ложно"
        if doubt:
            words += f"; {doubt}"
        words += ")"
    more = int(report.get("matches-total") or len(found)) - 1
    return words + (f", совпадений всего {more + 1}" if more > 0 else "")


def passed_words(report: dict) -> str:
    """Human-readable summary when no matches are found: what was checked and what was skipped.

    If workflow rules prevent creating an MR pipeline, that takes precedence since changes
    patterns do not matter when no MR pipeline will run.
    """
    files = int(report.get("files-total") or 0)
    workflow = report.get("workflow") or {}
    if workflow.get("creates") is False:
        words = f"правила workflow конвейер MR не заводят ({workflow.get('rule')})"
    else:
        words = (
            f"проверены шаблоны changes (заданий: {len(report.get('jobs') or [])}, шаблонов: "
            f"{report.get('patterns') or 0}) – файлы MR ({files}) под них не попадают"
        )
    unchecked = report.get("unchecked") or []
    return words + ("; не проверены: " + ", ".join(unchecked) if unchecked else "")


def unchecked_words(report: dict) -> str:
    """Human-readable message explaining why the check did not run."""
    reason = (report or {}).get("reason") or "причина неизвестна"
    return f"правила CI для файлов MR инструмент не проверял ({reason})"


__all__ = [
    "CONFIG",
    "Facts",
    "LoadError",
    "Loaded",
    "MR_EVENT",
    "Opaque",
    "ParseError",
    "Rule",
    "Rules",
    "Vague",
    "changes_rules",
    "changes_truth",
    "check",
    "compile_pattern",
    "config_location",
    "demand_words",
    "demands",
    "evaluate",
    "exists_truth",
    "first_rule",
    "load",
    "matches",
    "mr_variables",
    "parse",
    "passed_words",
    "rule_truth",
    "unchecked_words",
    "workflow_decision",
]
