#!/usr/bin/env python3
"""
Pre-tool-use hook: ask before high-blast-radius `gh` invocations.

Everything is allowed except commands matching a rule in DEFAULT_RULES (plus
any machine-local additions). A match returns permissionDecision "deny" (OpenCode
does not enforce "ask"), so the agent hands the command to Gordon to run.

A rule is a space-separated subcommand prefix, optionally followed by flags
that must also be present: "release create", "pr merge --admin". `gh api` is
matched as "api read" (GET) or "api write" (any other method, including the
implied POST of -f/-F), so a machine can deny "api write" or all of "api".

Machine-local overrides live in ~/.config/claude/gh-guard.json (untracked):

    {"deny": ["pr create", "pr comment"], "allow": ["release create"]}

"deny" adds rules; "allow" removes default rules (exact string match).

These agent write shapes are checked here and get a hard "deny" when they
stray from the allowed form (agents still confirm each one with Gordon first;
the hook only enforces the shape):

- PR reviews over the API: `gh api repos/<owner>/<repo>/pulls/<n>/reviews`
  with POST, whose `event` (from -f/-F fields or the --input JSON file) is
  absent (a pending review) or COMMENT. That exact shape skips the "api write"
  rule; any other write to a pulls/<n>/reviews path, and GraphQL review
  mutations, are denied.
- `gh pr review [<pr>] --approve` or `--comment` with a body, plus
  -b/--body, -F/--body-file and -R/--repo. Everything else is denied.
- `gh pr edit [<pr>]` with at least one of --base/-B <branch> (retarget a PR
  in a stack), --body-file/-F <path or -> and --title/-t <title>, each at most
  once, and --attach <file[#alt text]>, any number of times, plus -R/--repo. Any other edit (inline --body, labels, reviewers,
  milestone, ...) is denied. This needs `Bash(gh pr edit:*)` removed from
  permissions.deny in ~/.claude/settings.json, since a deny rule there wins
  over this hook.
- Review-thread replies and resolving, over `gh api`:
  `repos/<owner>/<repo>/pulls/<n>/comments/<id>/replies` with POST and only a
  `body` field (-f/-F/--raw-field/--field) or --input; and `gh api graphql`
  whose single `query` field is a mutation calling only resolveReviewThread /
  unresolveReviewThread (variables via other -f/-F fields). Both skip the
  "api write" rule; -H/--header and --hostname are denied on them, and every
  other write to a pulls/comments path or any other mutation stays an
  "api write".
- stack-keeper's server-side rebase: `gh api graphql -f query='mutation {
  updatePullRequestBranch(input: {..., updateMethod: REBASE}) { ... } }'`, on
  one line, the same flags as the thread mutations, exactly one top-level
  field, and exactly one `updateMethod` in its arguments, the literal REBASE
  (MERGE, a variable or an omitted method, which defaults to MERGE, stays an
  "api write").
- `gh stack unstack <stack-number>` (alias `delete`): exactly one numeric
  argument and no flags. `gh stack link <args...>`: one or more PR/stack
  numbers or https://github.com/<owner>/<repo>/pull/<n> URLs and no flags,
  since branch arguments get pushed and PRs auto-created, and --open marks
  PRs ready for review.
- The stack-keeper restack flow (~/.config/opencode/skills/stack-keeper):
  `gh stack checkout <stack-number>` (exactly one number, no flags: no
  picker, no branch names); `gh stack rebase` with no arguments besides
  --continue, --accept-base-change, --no-trunk, --upstack and --downstack
  (no --abort, --remote or branch); `gh stack push` with no arguments (no
  --no-atomic, no --remote). `gh stack sync|merge|submit|modify|init|add|
  alias` are denied: they prompt, merge, create PRs or rewrite the stack.
  `gh stack view` and the navigation subcommands are read-only/local and not
  checked; neither are `gh event listen` and `gh event subscription list`.
- `-h`/`--help` as a flag (not as another flag's value) on `gh pr edit`,
  `gh pr review` and the checked `gh stack` subcommands is allowed, since
  help never writes.
- `git push`: either a new branch (`git push [-u] origin <branch>`, absent
  from origin, checked live), or a follow-up fast-forward push to an existing
  `gordon/*` branch (`git push [-u]` or `git push [-u] origin <branch>`),
  checked with `git ls-remote` plus `git merge-base --is-ancestor`. Every other
  push (force, delete, refspecs, tags, mirror, protected names, other remotes)
  is denied.

A deny anywhere in a command line wins over an ask elsewhere in it.
"""
import json
import os
import re
import shlex
import subprocess
import sys

DEFAULT_RULES = [
    # Repo-level destructive.
    "repo delete",
    "repo archive",
    "repo unarchive",
    "repo rename",
    "repo edit",
    "repo deploy-key add",
    "repo deploy-key delete",
    # Releases, secrets and variables.
    "release create",
    "release delete",
    "release delete-asset",
    "release edit",
    "release upload",
    "secret set",
    "secret delete",
    "variable set",
    "variable delete",
    # Bypasses branch protection and required checks.
    "pr merge --admin",
    # Raw API writes can reach any of the above.
    "api write",
    # Aliases and extensions can wrap any of the above under a new name.
    "alias set",
    "alias import",
    "extension install",
    "extension exec",
]

CONFIG_PATH = os.path.expanduser("~/.config/claude/gh-guard.json")

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

# `gh api` defaults to GET but switches to POST as soon as a parameter is
# attached, so these are writes even with no -X flag.
PARAMETER_FLAGS = ("-f", "--raw-field", "-F", "--field", "--input")

# Flags that take a value, so the value is not mistaken for a subcommand.
VALUE_FLAGS = ("-R", "--repo", "--hostname")

# shlex's punctuation_chars set; a token made only of these is a shell operator.
PUNCTUATION = set("();<>|&")

# A `<<DELIM`, `<<-DELIM` or quoted `<<'DELIM'` heredoc operator, not `<<<`.
HEREDOC = re.compile(r"(?<!<)<<(?!<)-?[ \t]*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")

# Commands that run their arguments as another command.
WRAPPERS = {"env", "command", "builtin", "exec", "nohup", "time", "sudo", "xargs", "nice"}
SHELLS = {"sh", "bash", "zsh", "fish", "dash", "ksh"}

# Built-in short names for guarded top-level commands.
ALIASES = {"ext": "extension", "extensions": "extension"}
SUBCOMMAND_ALIASES = {("secret", "remove"): "delete", ("variable", "remove"): "delete"}

# Shell keywords that can precede a command, as in `if ...; then gh ...; fi`.
KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "}"}

# `gh api` flags, for parsing a PR review call.
API_VALUE_FLAGS = {"-X", "--method", "-f", "--raw-field", "-F", "--field", "--input",
                   "-q", "--jq", "-t", "--template", "-H", "--header", "--hostname",
                   "-p", "--preview", "--cache"}
API_BOOL_FLAGS = {"--silent", "-i", "--include", "--paginate", "--slurp", "--verbose"}
# Allowed on a review POST; -H could override the method, --hostname the host.
REVIEW_API_FLAGS = {"-X", "--method", "-f", "--raw-field", "-F", "--field", "--input",
                    "-q", "--jq", "-t", "--template", "--silent", "-i", "--include", "--verbose"}
REVIEW_ENDPOINT = re.compile(r"/?repos/[\w.{}-]+/[\w.{}-]+/pulls/\d+/reviews")
REVIEW_PATH = re.compile(r"pulls/[^/]+/reviews", re.IGNORECASE)
REVIEW_EVENTS = {"COMMENT"}

# `gh pr review` flags.
PR_REVIEW_MODES = {"--approve": "approve", "-a": "approve", "--comment": "comment", "-c": "comment"}
PR_REVIEW_BODY_FLAGS = {"--body", "-b", "--body-file", "-F"}
PR_REVIEW_VALUE_FLAGS = PR_REVIEW_BODY_FLAGS | {"--repo", "-R"}

# `gh pr edit`: only --base, --body-file, --title and --attach, plus the repo to run it in.
PR_EDIT_BASE_FLAGS = {"--base", "-B"}
PR_EDIT_BODY_FILE_FLAGS = {"--body-file", "-F"}
PR_EDIT_TITLE_FLAGS = {"--title", "-t"}
PR_EDIT_ATTACH_FLAGS = {"--attach"}
PR_EDIT_VALUE_FLAGS = (PR_EDIT_BASE_FLAGS | PR_EDIT_BODY_FILE_FLAGS | PR_EDIT_TITLE_FLAGS
                       | PR_EDIT_ATTACH_FLAGS | {"--repo", "-R"})
PR_EDIT_BASE_NAME = re.compile(r"[A-Za-z0-9._/-]+")

# Review-thread replies: POST pulls/<n>/comments/<id>/replies.
REPLY_ENDPOINT = re.compile(r"/?repos/[\w.{}-]+/[\w.{}-]+/pulls/\d+/comments/\d+/replies")
REPLY_FIELD_FLAGS = {"-f", "--raw-field", "-F", "--field"}

# GraphQL mutations that only resolve or unresolve review threads.
THREAD_MUTATIONS = {"resolveReviewThread", "unresolveReviewThread"}
BRANCH_UPDATE_MUTATION = "updatePullRequestBranch"
GRAPHQL_NOISE = re.compile(r'"""(?:\\"""|[\s\S])*?"""|"(?:\\.|[^"\\\n])*"|#[^\n]*')
GRAPHQL_HEADER = re.compile(r"\s*(?:\w+)?\s*(?:\([^(){}]*\))?\s*")
GRAPHQL_NAME = re.compile(r"[A-Za-z_]\w*")

# `gh stack`: unstack/delete takes one stack number, link takes PR/stack numbers or PR URLs.
HELP_FLAGS = {"-h", "--help"}
STACK_NUMBER = re.compile(r"[0-9]+")
STACK_LINK_ARG = re.compile(r"[0-9]+|https://github\.com/[\w.-]+/[\w.-]+/pull/[0-9]+")
STACK_REBASE_FLAGS = {"--continue", "--accept-base-change", "--no-trunk", "--upstack", "--downstack"}
STACK_CHECKED = {"unstack", "delete", "link", "checkout", "rebase", "push"}
STACK_DENIED = {"sync", "merge", "submit", "modify", "init", "add", "alias"}

# `git push`.
PROTECTED = re.compile(r"(dev|develop|main|master|staging|production|prod|release[/-].*|hotfix[/-].*)")
FOLLOW_UP_PREFIX = "gordon/"
BRANCH_NAME = re.compile(r"[A-Za-z0-9._/-]+")
UPSTREAM_FLAGS = {"-u", "--set-upstream"}
GIT_HARMLESS_GLOBALS = {"--no-pager", "-P", "--no-optional-locks"}
PUSH_DEFAULTS = {None, "simple", "current", "upstream"}
PUSH_HELP = ("Agents may only run `git push [-u] origin <branch>` for a new branch, or "
             "`git push [-u] [origin <branch>]` as a fast-forward to an existing gordon/* "
             "branch. Print anything else for Gordon to run.")

DECISIONS = []
_RULES = None


def ask(reason):
    # Guarded rules hard-block: OpenCode ignores "ask" and would run the command.
    # Gordon runs these himself.
    DECISIONS.append(("deny", f"[gh-guard] BLOCKED (run it yourself): {reason}"))


def deny(reason):
    DECISIONS.append(("deny", f"[gh-guard] BLOCKED: {reason}"))


def rules():
    global _RULES
    if _RULES is None:
        _RULES = load_rules()
    return _RULES


def load_rules():
    rules = [" ".join(r.split()) for r in DEFAULT_RULES]
    try:
        with open(CONFIG_PATH) as f:
            config = json.load(f)
    except FileNotFoundError:
        return rules
    except (OSError, ValueError) as exc:
        # A broken config must not silently loosen a machine meant to be strict.
        ask(f"cannot read {CONFIG_PATH} ({exc}); asking for every gh command")
        return rules
    allow = {" ".join(r.split()) for r in config.get("allow", [])}
    rules = [r for r in rules if r not in allow]
    rules += [" ".join(r.split()) for r in config.get("deny", [])]
    return rules


def strip_heredocs(command):
    """Split heredoc bodies out of the command line.

    Returns the command with bodies removed, plus the bodies that still run as
    commands: those fed to a shell, and unquoted ones with a command
    substitution. Plain text bodies (commit messages, file contents) are dropped.
    """
    kept = []
    executed = []
    pending = []  # (delimiter, fed to a shell, delimiter quoted), in order
    body = []
    for line in command.split("\n"):
        if pending:
            if line.lstrip("\t") != pending[0][0]:
                body.append(line)
                continue
            _, to_shell, quoted = pending.pop(0)
            text = "\n".join(body)
            body = []
            if to_shell or (not quoted and ("$(" in text or "`" in text)):
                executed.append(text)
            continue
        kept.append(line)
        # Any shell or eval on the line, so `cat <<EOF | bash` counts too.
        to_shell = any(os.path.basename(w) in SHELLS | {"eval"} for w in line.split())
        for m in HEREDOC.finditer(line):
            pending.append((m.group(2), to_shell, bool(m.group(1))))
    if pending:
        # Unterminated heredoc: check what would have been its body.
        executed.append("\n".join(body))
    return "\n".join(kept), executed


def tokenize(command):
    """Split a command line into tokens, honouring quotes and grouping operators."""
    # shlex treats newlines as plain whitespace, which would glue the next line's
    # command onto this one; make them separators like `;`. Backticks start a
    # command substitution, so they separate commands too.
    command = command.replace("\\\n", "").replace("\n", " ; ").replace("`", " ; ")
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    return list(lexer)


def is_operator(token):
    return bool(token) and all(char in PUNCTUATION for char in token)


def commands(tokens):
    """Yield the token list of each command in the pipeline."""
    current = []
    for token in tokens:
        if is_operator(token):
            yield current
            current = []
        else:
            current.append(token)
    yield current


def has_write_method(args):
    for index, arg in enumerate(args):
        if arg in ("-X", "--method"):
            value = args[index + 1] if index + 1 < len(args) else None
        elif arg.startswith("--method="):
            value = arg[len("--method=") :]
        elif arg.startswith("-X") and len(arg) > 2:
            value = arg[2:].lstrip("=")
        else:
            continue
        if value and value.strip().upper() in WRITE_METHODS:
            return True
    return False


def has_parameter_flag(args):
    for arg in args:
        if arg in PARAMETER_FLAGS:
            return True
        if arg.startswith(("--raw-field=", "--field=", "--input=")):
            return True
        if not arg.startswith("--") and len(arg) > 2 and arg[:2] in ("-f", "-F"):
            return True
    return False


def positionals(args):
    result = []
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg in VALUE_FLAGS:
            skip = True
        elif not arg.startswith("-"):
            result.append(arg)
    return result


def words(args):
    """The subcommand words a rule is matched against."""
    positional = positionals(args)
    if positional:
        positional[0] = ALIASES.get(positional[0], positional[0])
    if len(positional) > 1:
        positional[1] = SUBCOMMAND_ALIASES.get(tuple(positional[:2]), positional[1])
    if positional[:1] == ["api"]:
        write = has_write_method(args) or has_parameter_flag(args)
        return ["api", "write" if write else "read"]
    return positional


def matches(rule, args, command_words):
    parts = rule.split()
    prefix = [p for p in parts if not p.startswith("-")]
    flags = [p for p in parts if p.startswith("-")]
    if command_words[: len(prefix)] != prefix:
        return False
    return all(any(a == f or a.startswith(f + "=") for a in args) for f in flags)


def parse_api_args(args):
    """Split `gh api` arguments into the endpoint, (flag, value) pairs and unknown flags."""
    endpoint, pairs, unknown = None, [], []
    index = 1  # args[0] is "api"
    while index < len(args):
        arg = args[index]
        index += 1
        if not arg.startswith("-") or arg == "-":
            if endpoint is None:
                endpoint = arg
            else:
                unknown.append(arg)
            continue
        if arg.startswith("--") and "=" in arg:
            flag, _, value = arg.partition("=")
        elif not arg.startswith("--") and len(arg) > 2 and arg[:2] in API_VALUE_FLAGS:
            flag, value = arg[:2], arg[2:].removeprefix("=")
        elif arg in API_VALUE_FLAGS:
            flag = arg
            value = args[index] if index < len(args) else None
            index += 1
        else:
            flag, value = arg, None
        if flag in API_BOOL_FLAGS and value is None:
            pairs.append((flag, None))
        elif flag in API_VALUE_FLAGS and value is not None:
            pairs.append((flag, value))
        else:
            unknown.append(arg)
    return endpoint, pairs, unknown


def review_event_problem(event):
    if event is None or (isinstance(event, str) and event.upper() in REVIEW_EVENTS):
        return None
    return f"review event `{event}` is not allowed (only absent/PENDING or COMMENT)"


def review_input_problem(path, directory):
    if path == "-" or directory is None:
        return "--input must be a readable file, not stdin"
    try:
        with open(os.path.join(directory, os.path.expanduser(path))) as f:
            body = json.load(f)
    except (OSError, ValueError) as exc:
        return f"cannot read --input {path} as JSON ({exc})"
    if not isinstance(body, dict):
        return f"--input {path} is not a JSON object"
    return review_event_problem(body.get("event"))


def review_api_problem(endpoint, pairs, unknown, directory):
    """Why a write to a pulls/<n>/reviews path is not the allowed shape, or None."""
    if not REVIEW_ENDPOINT.fullmatch(endpoint):
        return f"only `repos/<owner>/<repo>/pulls/<n>/reviews` may be written, not `{endpoint}`"
    if unknown:
        return f"unexpected arguments: {' '.join(unknown)}"
    for flag, value in pairs:
        if flag not in REVIEW_API_FLAGS:
            return f"flag {flag} is not allowed on a review POST"
        if flag in ("-X", "--method") and value.strip().upper() != "POST":
            return f"method {value} is not allowed (POST only)"
        if flag in ("-f", "--raw-field", "-F", "--field"):
            key, _, field_value = value.partition("=")
            if not key.lower().startswith("event"):
                continue
            if key != "event" or field_value.startswith("@"):
                return f"review event field `{value}` is not allowed"
            problem = review_event_problem(field_value)
            if problem:
                return problem
        if flag == "--input":
            problem = review_input_problem(value, directory)
            if problem:
                return problem
    return None


def check_api_review(tokens, args, directory):
    """Deny bad PR review writes; True when this is the allowed review POST."""
    endpoint, pairs, unknown = parse_api_args(args)
    methods = {v.strip().upper() for f, v in pairs if f in ("-X", "--method")}
    if not (methods & WRITE_METHODS or (not methods and has_parameter_flag(args))):
        return False
    shown = " ".join(tokens)
    if endpoint == "graphql":
        if any(v and "pullrequestreview" in v.lower() for _, v in pairs):
            deny(f"`{shown}`: GraphQL PR review mutations are not allowed; use the REST reviews endpoint")
        return False
    if endpoint is None or not REVIEW_PATH.search(endpoint):
        return False
    problem = review_api_problem(endpoint, pairs, unknown, directory)
    if problem:
        deny(f"`{shown}`: {problem}")
        return False
    return True


def check_pr_review(tokens, args):
    shown = " ".join(tokens)
    if args[:2] != ["pr", "review"]:
        deny(f"`{shown}`: write `gh pr review [<pr>] --approve ...` with no flags before `review`")
        return
    modes, has_body, prs = set(), False, []
    index = 2
    while index < len(args):
        arg = args[index]
        index += 1
        flag, eq, _ = arg.partition("=") if arg.startswith("--") else (arg, "", "")
        if arg in HELP_FLAGS:
            return
        if flag in PR_REVIEW_MODES and not eq:
            modes.add(PR_REVIEW_MODES[flag])
        elif flag in PR_REVIEW_VALUE_FLAGS:
            if not eq:
                if index >= len(args):
                    deny(f"`{shown}`: {flag} needs a value")
                    return
                index += 1
            has_body = has_body or flag in PR_REVIEW_BODY_FLAGS
        elif arg.startswith("-"):
            deny(f"`{shown}`: flag {arg} is not allowed; only --approve, or --comment with a body")
            return
        else:
            prs.append(arg)
    if len(prs) > 1:
        deny(f"`{shown}`: more than one pull request")
    elif len(modes) != 1:
        deny(f"`{shown}`: use exactly one of --approve or --comment")
    elif modes == {"comment"} and not has_body:
        deny(f"`{shown}`: --comment needs -b/--body or -F/--body-file")


def check_pr_edit(tokens, args):
    """Allow `gh pr edit [<pr>]` changing only --base, --body-file, --title and --attach (and -R)."""
    shown = " ".join(tokens)
    if args[:2] != ["pr", "edit"]:
        deny(f"`{shown}`: write `gh pr edit [<pr>] --base <branch>` with no flags before `edit`")
        return
    values = {"base": [], "body-file": [], "title": [], "attach": []}
    prs = []
    index = 2
    while index < len(args):
        arg = args[index]
        index += 1
        if arg in HELP_FLAGS:
            return
        flag, eq, value = arg.partition("=") if arg.startswith("--") else (arg, "", "")
        if not arg.startswith("--") and arg[:2] in PR_EDIT_VALUE_FLAGS and len(arg) > 2:
            flag, eq, value = arg[:2], "=", arg[2:].removeprefix("=")
        if flag in PR_EDIT_VALUE_FLAGS:
            if not eq:
                if index >= len(args):
                    deny(f"`{shown}`: {flag} needs a value")
                    return
                value = args[index]
                index += 1
            if flag in PR_EDIT_BASE_FLAGS:
                values["base"].append(value)
            elif flag in PR_EDIT_BODY_FILE_FLAGS:
                values["body-file"].append(value)
            elif flag in PR_EDIT_TITLE_FLAGS:
                values["title"].append(value)
            elif flag in PR_EDIT_ATTACH_FLAGS:
                values["attach"].append(value)
        elif arg.startswith("-"):
            deny(f"`{shown}`: flag {arg} is not allowed; "
                 "`gh pr edit` may only change --base, --body-file, --title or --attach")
            return
        else:
            prs.append(arg)
    if len(prs) > 1:
        deny(f"`{shown}`: more than one pull request")
        return
    if not any(values.values()):
        deny(f"`{shown}`: use at least one of --base <branch>, --body-file <path>, --title <title> or --attach <file>")
        return
    for name, given in values.items():
        if len(given) > 1 and name != "attach":
            deny(f"`{shown}`: --{name} given more than once")
            return
    base, body_file = values["base"], values["body-file"]
    bad_attach = [a for a in values["attach"] if not a or a.startswith("-")]
    if bad_attach:
        deny(f"`{shown}`: --attach needs a file path (optionally `#alt text`), not `{bad_attach[0]}`")
        return
    if base and (not PR_EDIT_BASE_NAME.fullmatch(base[0]) or base[0].startswith("-")
                 or ".." in base[0]):
        deny(f"`{shown}`: not a plain branch name: {base[0]}")
    elif body_file and (not body_file[0] or (body_file[0].startswith("-") and body_file[0] != "-")):
        deny(f"`{shown}`: --body-file needs a path or - for stdin, not `{body_file[0]}`")


def reply_api_problem(pairs, unknown):
    """Why a write to a review-comment replies endpoint is not the allowed shape, or None."""
    if unknown:
        return f"unexpected arguments: {' '.join(unknown)}"
    has_body = False
    for flag, value in pairs:
        if flag not in REVIEW_API_FLAGS:
            return f"flag {flag} is not allowed on a review reply"
        if flag in ("-X", "--method") and value.strip().upper() != "POST":
            return f"method {value} is not allowed (POST only)"
        if flag in REPLY_FIELD_FLAGS:
            if value.partition("=")[0] != "body":
                return f"field `{value}` is not allowed; a reply takes only `body`"
            has_body = True
        if flag == "--input":
            has_body = True
    return None if has_body else "a reply needs a body (-f body=... or --input <file>)"


def api_is_write(args, pairs):
    methods = {v.strip().upper() for f, v in pairs if f in ("-X", "--method")}
    return bool(methods & WRITE_METHODS or (not methods and has_parameter_flag(args)))


def check_api_reply(tokens, args):
    """Deny bad review-thread reply writes; True when this is the allowed reply POST."""
    endpoint, pairs, unknown = parse_api_args(args)
    if endpoint is None or not REPLY_ENDPOINT.fullmatch(endpoint) or not api_is_write(args, pairs):
        return False
    problem = reply_api_problem(pairs, unknown)
    if problem:
        deny(f"`{' '.join(tokens)}`: {problem}")
        return False
    return True


def graphql_mutation_fields(document):
    """The top-level field names of a single-mutation document, or None when unsure."""
    text = GRAPHQL_NOISE.sub(lambda m: '""' if m.group(0)[0] == '"' else " ", document)
    text = text.replace(",", " ")
    head = re.match(r"\s*mutation\b", text)
    start = text.find("{")
    if not head or start < 0 or not GRAPHQL_HEADER.fullmatch(text, head.end(), start):
        return None
    depth, top, end = 0, [], None
    for index in range(start, len(text)):
        char = text[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                end = index
                break
            top.append(" ")
        elif depth == 1:
            top.append(char)
    if end is None or text[end + 1 :].strip():
        return None
    cleaned, parens = [], 0
    for char in "".join(top):
        if char == "(":
            if parens == 0:
                cleaned.append("()")
            parens += 1
        elif char == ")":
            parens -= 1
            if parens < 0:
                return None
        elif parens == 0:
            cleaned.append(char)
    if parens:
        return None
    tokens = re.findall(r"\.\.\.|\(\)|[A-Za-z_]\w*|\S", "".join(cleaned))
    fields, index = [], 0
    while index < len(tokens):
        if not GRAPHQL_NAME.fullmatch(tokens[index]):
            return None
        if index + 1 < len(tokens) and tokens[index + 1] == ":":
            index += 2
        if index >= len(tokens) or not GRAPHQL_NAME.fullmatch(tokens[index]):
            return None
        if index + 1 >= len(tokens) or tokens[index + 1] != "()":
            return None
        fields.append(tokens[index])
        index += 2
    return fields or None


def mutation_query(args):
    """The single inline `query` of a `gh api graphql` POST with only allowed flags, or None."""
    endpoint, pairs, unknown = parse_api_args(args)
    if endpoint != "graphql" or unknown or not api_is_write(args, pairs):
        return None
    for flag, value in pairs:
        if flag not in REVIEW_API_FLAGS or flag == "--input":
            return None
        if flag in ("-X", "--method") and value.strip().upper() != "POST":
            return None
    queries = [v.partition("=")[2] for f, v in pairs
               if f in REPLY_FIELD_FLAGS and v.partition("=")[0] == "query"]
    if len(queries) != 1 or queries[0].startswith("@"):
        return None
    return queries[0]


def is_thread_mutation(args):
    """True for `gh api graphql` whose only query is a resolve/unresolveReviewThread mutation."""
    query = mutation_query(args)
    fields = graphql_mutation_fields(query) if query else None
    return fields is not None and all(name in THREAD_MUTATIONS for name in fields)


def is_branch_rebase_mutation(args):
    """True for `gh api graphql` whose query is one updatePullRequestBranch call with a literal updateMethod: REBASE."""
    query = mutation_query(args)
    if not query or graphql_mutation_fields(query) != [BRANCH_UPDATE_MUTATION]:
        return False
    text = GRAPHQL_NOISE.sub(lambda m: '""' if m.group(0)[0] == '"' else " ", query)
    call = re.search(BRANCH_UPDATE_MUTATION + r"\s*\(", text)
    depth, start = 0, call.end() - 1
    for index in range(start, len(text)):
        depth += {"(": 1, ")": -1}.get(text[index], 0)
        if depth == 0:
            break
    return re.findall(r"\bupdateMethod\s*:\s*(\$?\w+)", text[start:index]) == ["REBASE"]


def check_stack(tokens, args):
    """Allow only the shapes in the module docstring for unstack|delete|link|checkout|rebase|push."""
    shown = " ".join(tokens)
    subcommand = args[1] if args[:1] == ["stack"] and len(args) > 1 else None
    if subcommand not in STACK_CHECKED | STACK_DENIED:
        deny(f"`{shown}`: write `gh stack {args[1] if len(args) > 1 else 'unstack'} ...` "
             "with no flags before the subcommand")
        return
    rest = args[2:]
    flags = [a for a in rest if a.startswith("-")]
    if any(f in HELP_FLAGS for f in flags):
        return
    if subcommand in STACK_DENIED:
        deny(f"`{shown}`: `gh stack {subcommand}` is not allowed for agents; print it for Gordon")
    elif subcommand == "rebase":
        bad = [a for a in rest if a not in STACK_REBASE_FLAGS]
        if bad:
            deny(f"`{shown}`: `gh stack rebase` takes only {', '.join(sorted(STACK_REBASE_FLAGS))} "
                 f"(got {' '.join(bad)})")
    elif subcommand == "push":
        if rest:
            deny(f"`{shown}`: `gh stack push` takes no arguments (got {' '.join(rest)})")
    elif flags:
        deny(f"`{shown}`: `gh stack {subcommand}` takes no flags (got {' '.join(flags)})")
    elif subcommand == "checkout":
        if len(rest) != 1 or not STACK_NUMBER.fullmatch(rest[0]):
            deny(f"`{shown}`: `gh stack checkout` needs exactly one numeric stack number")
    elif subcommand == "link":
        bad = [a for a in rest if not STACK_LINK_ARG.fullmatch(a)]
        if not rest:
            deny(f"`{shown}`: `gh stack link` needs PR or stack numbers, or PR URLs")
        elif bad:
            deny(f"`{shown}`: only PR/stack numbers or PR URLs, not branch names: {' '.join(bad)}")
    elif len(rest) != 1 or not STACK_NUMBER.fullmatch(rest[0]):
        deny(f"`{shown}`: `gh stack {subcommand}` needs exactly one numeric stack number")


def is_readonly_graphql(args):
    """True for `gh api graphql` carrying only a query document: no mutation, no --input, no @file."""
    endpoint, pairs, unknown = parse_api_args(args)
    if endpoint != "graphql" or unknown:
        return False
    queries = [v.partition("=")[2] for f, v in pairs
               if f in ("-f", "--raw-field", "-F", "--field") and v.partition("=")[0] == "query"]
    if len(queries) != 1 or queries[0].startswith("@"):
        return False
    return not any(f == "--input" for f, _ in pairs) and "mutation" not in queries[0].lower()


def check_gh_command(tokens, via_xargs=False, directory=None):
    args = tokens[1:]
    if via_xargs:
        # xargs appends arguments that are unknown until it runs.
        ask(f"`{' '.join(tokens)}` run through xargs")
        return
    command_words = words(args)
    if command_words[:2] == ["pr", "review"]:
        check_pr_review(tokens, args)
    if command_words[:2] == ["pr", "edit"]:
        check_pr_edit(tokens, args)
    if command_words[:1] == ["stack"] and command_words[1:2] and command_words[1] in STACK_CHECKED | STACK_DENIED:
        check_stack(tokens, args)
    if command_words[:1] == ["api"] and check_api_review(tokens, args, directory):
        return
    if command_words[:1] == ["api"] and check_api_reply(tokens, args):
        return
    if command_words[:1] == ["api"] and is_thread_mutation(args):
        return
    if command_words[:1] == ["api"] and is_branch_rebase_mutation(args):
        return
    if command_words[:1] == ["api"] and is_readonly_graphql(args):
        return
    for rule in rules():
        if matches(rule, args, command_words):
            ask(f"`{' '.join(tokens)}` matches guarded rule `{rule}`")
            return


def change_directory(directory, target):
    """The directory after `cd`, or None when it cannot be known statically."""
    if directory is None or (target and (target.startswith("-") or "$" in target)):
        return None
    return os.path.normpath(os.path.join(directory, os.path.expanduser(target or "~")))


def git(directory, *args):
    return subprocess.run(["git", "-C", directory, *args], capture_output=True, text=True, timeout=20)


def git_config(directory, key):
    result = git(directory, "config", "--get-all", key)
    return (result.stdout.strip() or None) if result.returncode == 0 else None


def split_git(tokens, directory):
    """Resolve `git -C` and harmless global options; return the unsupported one, if any."""
    index = 1
    while index < len(tokens) and tokens[index].startswith("-"):
        flag = tokens[index]
        if flag == "-C" and index + 1 < len(tokens):
            directory = change_directory(directory, tokens[index + 1])
            index += 2
        elif flag in GIT_HARMLESS_GLOBALS:
            index += 1
        else:
            return directory, tokens[index:], flag
    return directory, tokens[index:], None


def push_config_problem(directory, branch, bare):
    if git_config(directory, "remote.origin.push"):
        return "remote.origin.push refspecs are configured"
    if (git_config(directory, "remote.origin.mirror") or "").lower() in ("true", "yes", "on", "1"):
        return "origin is configured as a mirror"
    push_url = git_config(directory, "remote.origin.pushurl")
    if push_url and push_url != git_config(directory, "remote.origin.url"):
        return "origin has a different pushurl, so the fast-forward check would not apply to it"
    if not bare:
        return None
    if git_config(directory, "push.default") not in PUSH_DEFAULTS:
        return "push.default would push more than the current branch"
    push_remote = git_config(directory, f"branch.{branch}.pushRemote") or git_config(directory, "remote.pushDefault")
    if push_remote not in (None, "origin"):
        return f"pushes go to remote `{push_remote}`, not origin"
    if (git_config(directory, f"branch.{branch}.remote") != "origin"
            or git_config(directory, f"branch.{branch}.merge") != f"refs/heads/{branch}"):
        return f"`{branch}` does not track origin/{branch}; use `git push origin {branch}`"
    return None


def push_problem(args, directory):
    """Why this `git push` is not an allowed shape, or None."""
    flags = [a for a in args if a.startswith("-")]
    positional = [a for a in args if not a.startswith("-")]
    bad_flags = [f for f in flags if f not in UPSTREAM_FLAGS]
    if bad_flags:
        return f"flags not allowed: {' '.join(bad_flags)}"
    if positional and (len(positional) != 2 or positional[0] != "origin"):
        return "use `git push`, `git push origin <branch>` or `git push -u origin <branch>`"
    if directory is None or not os.path.isdir(directory) or git(directory, "rev-parse", "--git-dir").returncode:
        return f"cannot resolve the repository for this push ({directory})"
    bare = not positional
    if bare:
        branch = git(directory, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip()
        if not branch:
            return "no current branch (detached HEAD?)"
    else:
        branch = positional[1]
    if not BRANCH_NAME.fullmatch(branch) or branch.startswith("-") or ".." in branch:
        return f"not a plain branch name (no refspecs): {branch}"
    if PROTECTED.fullmatch(branch):
        return f"`{branch}` is a protected branch"
    if git(directory, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode:
        return f"no local branch `{branch}` in {directory}"
    problem = push_config_problem(directory, branch, bare)
    if problem:
        return problem
    remote = git(directory, "ls-remote", "--exit-code", "--heads", "origin", f"refs/heads/{branch}")
    if remote.returncode == 2:
        return f"`{branch}` is new on origin; push it with `git push -u origin {branch}`" if bare else None
    if remote.returncode != 0:
        return f"could not check origin for `{branch}`: {remote.stderr.strip()}"
    if not branch.startswith(FOLLOW_UP_PREFIX):
        return f"`{branch}` already exists on origin and is not a {FOLLOW_UP_PREFIX}* branch"
    remote_tip = remote.stdout.split()[0]
    ancestor = git(directory, "merge-base", "--is-ancestor", remote_tip, f"refs/heads/{branch}")
    if ancestor.returncode == 1:
        return f"not a fast-forward: origin/{branch} has commits the local branch lacks"
    if ancestor.returncode != 0:
        return f"origin/{branch} tip {remote_tip[:12]} is not in the local repo; run `git fetch origin {branch}` first"
    return None


def check_git_command(tokens, directory, via_xargs):
    directory, args, unsupported = split_git(tokens, directory)
    shown = " ".join(tokens)
    if unsupported and "push" in args:
        deny(f"`{shown}`: git option {unsupported} is not allowed with push. {PUSH_HELP}")
        return
    if args[:1] != ["push"]:
        return
    if via_xargs:
        deny(f"`{shown}` run through xargs. {PUSH_HELP}")
        return
    problem = push_problem(args[1:], directory)
    if problem:
        deny(f"`{shown}`: {problem}. {PUSH_HELP}")


def strip_prefixes(tokens):
    """Drop VAR=value assignments and wrapper commands (with their flags)."""
    while tokens:
        head = tokens[0]
        if head in KEYWORDS:
            tokens = tokens[1:]
        elif "=" in head and not head.startswith("-"):
            tokens = tokens[1:]
        elif os.path.basename(head) in WRAPPERS:
            # Wrapper flags may take values (`sudo -u root`), so jump straight to
            # a gh or git in the wrapped command when there is one.
            for index, token in enumerate(tokens[1:], 1):
                if os.path.basename(token) in ("gh", "git"):
                    return tokens[index:], os.path.basename(head) == "xargs"
            tokens = tokens[1:]
            while tokens and tokens[0].startswith("-"):
                tokens = tokens[1:]
        else:
            return tokens, False
    return tokens, False


def script_flag(token):
    """True for -c and short-option groups containing it, like -lc or -ec."""
    return len(token) > 1 and token[0] == "-" and token[1] != "-" and "c" in token[1:]


def check_command(command, directory):
    command, bodies = strip_heredocs(command)
    for body in bodies:
        check_command(body, directory)
    try:
        tokens = tokenize(command)
    except ValueError:
        # Unbalanced quotes, so we cannot reason about the command.
        if "gh" in command.split():
            ask(f"unparseable command containing `gh`: {command}")
        if "push" in command:
            deny(f"unparseable command containing `push`: {command}")
        return
    for tokens, via_xargs in map(strip_prefixes, commands(tokens)):
        if not tokens:
            continue
        head = os.path.basename(tokens[0])
        if head in ("cd", "pushd"):
            directory = change_directory(directory, tokens[1] if len(tokens) > 1 else None)
        elif head == "gh":
            check_gh_command([head] + tokens[1:], via_xargs, directory)
        elif head == "git":
            check_git_command([head] + tokens[1:], directory, via_xargs)
        elif head == "eval":
            check_command(" ".join(tokens[1:]), directory)
        elif head in SHELLS:
            # `bash -c "gh ..."`: check the script string as its own command line.
            for index, token in enumerate(tokens[1:-1], 1):
                if script_flag(token):
                    check_command(tokens[index + 1], directory)
                    break


def evaluate(payload):
    """The (decision, reason) pairs for one hook payload."""
    del DECISIONS[:]
    if payload.get("tool_name") != "Bash":
        return []
    tool_input = payload.get("tool_input", {})
    directory = tool_input.get("workdir") or payload.get("cwd") or os.getcwd()
    check_command(tool_input.get("command", ""), directory)
    return list(DECISIONS)


def decision_output(decisions):
    for kind in ("deny", "ask"):
        reasons = [reason for decision, reason in decisions if decision == kind]
        if reasons:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": kind,
                    "permissionDecisionReason": "\n".join(reasons),
                }
            }
    return None


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        sys.exit(0)
    output = decision_output(evaluate(payload))
    if output:
        print(json.dumps(output))
    sys.exit(0)


if __name__ == "__main__":
    main()
