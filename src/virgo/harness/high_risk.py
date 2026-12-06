"""High-risk shell command detection (R2).

Guards against high-cost or irreversible mistakes (force pushes, protected-branch
pushes, deployments, remote/database deletion, curl|sh, recursive deletion outside
the workspace). Enforced in sandboxed modes; disabled by default in No-Limit mode
unless permissions.confirmHighRisk is set to true.
"""
from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from ..execution_policy import lexical_path

PROTECTED_BRANCHES = frozenset({"main", "master", "production", "prod"})

_REMOTE_DOWNLOADERS = frozenset({"curl", "wget", "fetch", "invoke-webrequest", "iwr", "irm"})

_SQL_IDENTIFIER = r'(?:[A-Za-z_][\w$]*|"(?:[^"]|"")*"|`(?:[^`]|``)*`|\[(?:[^\]]|\]\])*\]|\\"[^"]*\\")'
_SQL_TABLE = rf"(?>{_SQL_IDENTIFIER}(?:\s*\.\s*{_SQL_IDENTIFIER})*)"
_SQL_DESTRUCTIVE = re.compile(
    rf"\b(?:DROP\s+(?:DATABASE|TABLE|SCHEMA|CLUSTER)\b|TRUNCATE\s+(?:TABLE\s+)?(?:ONLY\s+)?{_SQL_TABLE}|"
    r"FLUSHALL\b|FLUSHDB\b)",
    re.IGNORECASE,
)

_SQL_DELETE_ALL = re.compile(
    rf"""\bDELETE\s+FROM\s+{_SQL_TABLE}(?=\s*(?:;|$|['"]))""",
    re.IGNORECASE,
)

_DB_CLIS = frozenset({
    "psql", "mysql", "mariadb", "sqlite3", "sqlcmd", "cockroach",
    "clickhouse-client", "duckdb", "snowsql", "bq", "cqlsh",
    "mongosh", "mongo", "redis-cli", "valkey-cli", "iredis",
    "pgcli", "mycli", "litecli", "usql",
})


@dataclass(frozen=True)
class HighRiskMatch:
    category: str
    reason: str
    snippet: str


def _segment_spans(command: str, *, split_pipes: bool):
    """Locate top-level command spans, preserving operator and quote positions."""
    quote = None
    start = i = 0
    while i < len(command):
        ch = command[i]
        if os.name != "nt" and ch == "\\" and quote != "'":
            i += 2
            continue
        if quote is not None:
            if ch == quote:
                quote = None
        elif ch in {"'", '"'}:
            quote = ch
        else:
            if ch == "#" and (i == start or command[i - 1] in " \t\r\n;|&(){}"):
                yield start, i
                newline = command.find("\n", i)
                start = i = newline + 1 if newline != -1 else len(command)
                continue
            if ch == "|" and command[i + 1:i + 2] == "&":
                if split_pipes:
                    yield start, i
                    start = i + 2
                i += 2
                continue
            paired = ch in "&|" and command[i + 1:i + 2] == ch
            if paired or ch in ";\n" or (split_pipes and ch == "|"):
                yield start, i
                i += 2 if paired else 1
                start = i
                continue
        i += 1
    yield start, len(command)


def _split_segments(command: str, *, split_pipes: bool = True) -> list[str]:
    return [segment for start, end in _segment_spans(command, split_pipes=split_pipes)
            if (segment := command[start:end].strip())]


def _strip_outer_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in {"'", '"'}:
        return token[1:-1]
    return token


_SUDO_VALUE_OPTS = frozenset({
    "-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-T", "-U",
    "--user", "--group", "--close-from", "--chdir", "--host", "--prompt", "--role", "--type", "--other-user",
})
_SUDO_SHORT_VALUE_CHARS = frozenset("ugCDhprtTU")
_ENV_VALUE_OPTS = frozenset({"-u", "--unset", "-C", "--chdir"})


def _split_tokens(text: str) -> list[str]:
    try:
        lex = shlex.shlex(text, posix=True)
        lex.whitespace_split = True
        lex.commenters = ""
        if os.name == "nt":
            lex.escape = ""
        return list(lex)
    except ValueError:
        tokens = text.split()
        if os.name == "nt":
            tokens = [_strip_outer_quotes(tok) for tok in tokens]
        return tokens


def _tokenize(segment: str) -> list[str]:
    tokens = _split_tokens(segment)
    # Strip leading env assignments (FOO=bar) and sudo/env/command wrappers.
    idx = 0
    expansions = 0
    while idx < len(tokens):
        if not tokens[idx]:
            break
        tok = tokens[idx].lstrip("({")
        if not tok or tok in {"if", "then", "elif", "else", "do", "!"}:
            idx += 1
            continue
        tokens[idx] = tok
        if "=" in tok and not tok.startswith("-") and tok.split("=", 1)[0].isidentifier():
            idx += 1
            continue
        wrapper = Path(tok).name.lower().removesuffix(".exe")
        if wrapper == "sudo":
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                opt = tokens[idx]
                if opt == "--":
                    idx += 1
                    break
                if opt in _SUDO_VALUE_OPTS or (
                    len(opt) > 2 and not opt.startswith("--") and "=" not in opt
                    and opt[-1] in _SUDO_SHORT_VALUE_CHARS
                    and not any(ch in _SUDO_SHORT_VALUE_CHARS for ch in opt[1:-1])
                ):
                    idx += 2
                else:
                    idx += 1
            continue
        if wrapper == "env":
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                opt = tokens[idx]
                if opt == "--":
                    idx += 1
                    break
                if opt in {"-S", "--split-string"} and idx + 1 < len(tokens) and expansions < 4:
                    tokens = [*_split_tokens(tokens[idx + 1]), *tokens[idx + 2 :]]
                    idx = 0
                    expansions += 1
                    break
                if (opt.startswith("--split-string=") or (opt.startswith("-S") and len(opt) > 2)) and expansions < 4:
                    split_arg = opt.partition("=")[2] if opt.startswith("--split-string=") else opt[2:]
                    tokens = [*_split_tokens(split_arg), *tokens[idx + 1 :]]
                    idx = 0
                    expansions += 1
                    break
                idx += 2 if opt in _ENV_VALUE_OPTS else 1
            continue
        if wrapper in {"command", "nohup", "time"}:
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                opt = tokens[idx]
                idx += 1
                if opt == "--":
                    break
            continue
        break
    result = tokens[idx:]
    while result:
        last = result[-1]
        if last.endswith(")") and last.count(")") > last.count("("):
            last = last[:-1]
        elif last.endswith("}") and last.count("}") > last.count("{"):
            last = last[:-1]
        else:
            break
        if last:
            result[-1] = last
        else:
            result.pop()
    return result


def _shell_executes_stdin(tokens: list[str]) -> bool:
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            return i + 1 == len(tokens) or tokens[i + 1] == "-"
        if tok in {"-o", "+o", "--rcfile", "--init-file"}:
            i += 2
            continue
        if tok in {"-c", "--command"}:
            return False
        if tok == "-" or not tok.startswith(("-", "+")):
            return tok == "-"
        if tok.startswith("-") and not tok.startswith("--"):
            if "c" in tok[1:]:
                return False
            if "s" in tok[1:]:
                return True
            if tok.endswith("o"):
                i += 2
                continue
        i += 1
    return True


def _powershell_executes_stdin(tokens: list[str]) -> bool:
    i = 1
    while i < len(tokens):
        tok = tokens[i].lower()
        if tok in {"-c", "-command", "-f", "-file"}:
            return i + 1 < len(tokens) and tokens[i + 1] == "-"
        if tok.startswith(("-c:", "-command:", "-f:", "-file:")):
            return tok.partition(":")[2] == "-"
        if tok.partition(":")[0] in {"-e", "-ec", "-encodedcommand"}:
            return False
        if tok in {"-executionpolicy", "-ep", "-inputformat", "-outputformat", "-workingdirectory",
                   "-wd", "-configurationname", "-custompipename", "-settingsfile"}:
            i += 2
            continue
        if tok == "-" or not tok.startswith("-"):
            return tok == "-"
        i += 1
    return True


_INTERPRETER_OPTIONS = {
    "python": ("cm", "WX", {"-W", "-X", "--check-hash-based-pycs"}),
    "node": ("ep", "rC", {"-r", "--require", "--import", "--loader", "--conditions", "-C",
                          "--env-file", "--inspect-port", "--max-old-space-size", "--title"}),
    "perl": ("eE", "IMmdVx", {"-I", "-M", "-m", "-x"}),
    "ruby": ("e", "IrCEKF", {"-I", "-r", "-C", "-E", "-K", "-F"}),
}


def _executes_stdin_code(tokens: list[str]) -> bool:
    if not tokens:
        return False
    cmd = Path(tokens[0]).name.lower().removesuffix(".exe")
    if cmd in {"iex", "invoke-expression"}:
        return True
    if cmd in {"sh", "bash", "zsh", "dash", "ksh", "fish"}:
        return _shell_executes_stdin(tokens)
    if cmd in {"powershell", "pwsh"}:
        return _powershell_executes_stdin(tokens)
    if cmd in {"python2", "python3"} or re.fullmatch(r"python[23]\.\d+", cmd):
        cmd = "python"
    if cmd not in _INTERPRETER_OPTIONS:
        return False
    code_chars, value_chars, value_flags = _INTERPRETER_OPTIONS[cmd]
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            return i + 1 == len(tokens) or tokens[i + 1] == "-"
        if tok == "-" or not tok.startswith("-"):
            return tok == "-"
        if tok in value_flags:
            i += 2
            continue
        if tok.startswith("--"):
            if cmd == "node" and tok.partition("=")[0] in {"--eval", "--print"}:
                return False
        else:
            for pos, ch in enumerate(tok[1:], 1):
                if ch in code_chars:
                    return False
                if ch in value_chars:
                    if cmd != "perl" and pos == len(tok) - 1:
                        i += 1
                    break
        i += 1
    return True


def _is_protected_ref(ref: str) -> bool:
    cleaned = ref.lstrip("+").strip()
    if ":" in cleaned:
        _, _, dest = cleaned.rpartition(":")
        cleaned = dest
    for prefix in ("refs/heads/", "refs/remotes/origin/"):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix):]
    return cleaned in PROTECTED_BRANCHES or cleaned.startswith("release/")


def _check_git(tokens: list[str], segment: str) -> HighRiskMatch | None:
    # Skip global git options like -C <dir>, -c k=v, --git-dir=...
    i = 1
    while i < len(tokens) and tokens[i].startswith("-"):
        opt = tokens[i]
        i += 2 if opt in {"-C", "-c", "--git-dir", "--work-tree", "--namespace"} else 1
    if i >= len(tokens):
        return None
    sub = tokens[i]
    rest = tokens[i + 1 :]
    if sub == "push":
        positional, flags = _split_cli_args(
            [sub, *rest], frozenset({"-o", "--push-option", "--repo", "--receive-pack", "--exec"}),
        )
        if any(
            t in {"-d", "-f", "--force", "--force-with-lease", "--force-if-includes", "--mirror", "--delete"}
            or t.startswith("--force-with-lease=")
            for t in flags
        ) or any(t.startswith("+") or (t.startswith(":") and len(t) > 1) for t in positional):
            return HighRiskMatch("git_force_push", "Git force/destructive push can overwrite or delete remote history.", segment)
        # git push <remote> <refspec...> or git push <branch>
        if any(_is_protected_ref(ref) for ref in positional[1:]):
            return HighRiskMatch("git_protected_branch", "Git push targets a protected branch (main/master/prod/release).", segment)
    elif sub == "reset" and "--hard" in rest:
        return HighRiskMatch("git_reset_hard", "git reset --hard discards uncommitted working-tree changes.", segment)
    elif sub == "clean":
        force = False
        args = iter(rest)
        for tok in args:
            if tok == "--":
                break
            if tok == "--dry-run":
                return None
            if tok == "--force":
                force = True
            elif tok == "--exclude":
                next(args, None)
            elif tok.startswith("-") and not tok.startswith("--"):
                flags, exclude, pattern = tok[1:].partition("e")
                if "n" in flags:
                    return None
                if "f" in flags:
                    force = True
                if exclude and not pattern:
                    next(args, None)
        if force:
            return HighRiskMatch("git_clean_force", "git clean -f permanently deletes untracked files.", segment)
    return None


def _outside_workspace(raw_target: str, cwd: Path, workspace: Path) -> bool:
    text = _strip_outer_quotes(raw_target.strip()).strip()
    if not text:
        return False
    if text in {"/", "/*", "~", "$HOME", "${HOME}"} or text.lower() == "%userprofile%":
        return True
    if text.lower().startswith(("%userprofile%\\", "%userprofile%/")):
        text = "~/" + text[len("%USERPROFILE%/"):].replace("\\", "/")
    elif text.startswith(("$HOME/", "${HOME}/")):
        text = "~/" + text.partition("/")[2]
    try:
        resolved = lexical_path(text, cwd).resolve()
    except (ValueError, OSError):
        return True
    return resolved == workspace or not resolved.is_relative_to(workspace)


def _check_recursive_delete(tokens: list[str], segment: str, cwd: Path, workspace: Path) -> HighRiskMatch | None:
    cmd = Path(tokens[0]).name.lower().removesuffix(".exe")
    rest = tokens[1:]
    windows_delete = cmd in {"del", "erase", "rmdir", "rd"}
    if cmd == "rm":
        recursive = False
        targets = []
        args = iter(rest)
        for tok in args:
            if tok == "--":
                targets.extend(args)
                break
            if tok.startswith("-"):
                if tok == "--recursive" or (not tok.startswith("--") and "r" in tok.lower()):
                    recursive = True
            else:
                targets.append(tok)
    elif cmd in {"remove-item", "ri"}:
        recursive = any(t.lower() in {"-recurse", "-r"} for t in rest)
        targets = []
        for tok in rest:
            if tok.lower().startswith(("-path:", "-literalpath:")):
                targets.append(tok.partition(":")[2])
            elif not tok.startswith("-"):
                targets.append(tok)
    elif windows_delete:
        recursive = any(t.startswith("/") and "s" in t.lower().split("/") for t in rest)
        targets = [t for t in rest if not t.startswith(("-", "/"))]
    else:
        return None
    if recursive:
        for target in targets:
            foreign_drive = windows_delete and (os.name != "nt" or not workspace.drive) and PureWindowsPath(target).drive
            if foreign_drive or _outside_workspace(target, cwd, workspace):
                return HighRiskMatch(
                    "recursive_delete_outside_workspace",
                    f"Recursive deletion targets path outside workspace: {target}",
                    segment,
                )
    return None


_DEPLOY_VALUE_FLAGS: dict[str, frozenset[str]] = {
    "kubectl": frozenset({
        "-n", "--namespace", "--context", "--kubeconfig", "--cluster", "--user",
        "-s", "--server", "--as", "--as-group", "--as-uid", "--token", "--request-timeout",
        "-f", "--filename", "-o", "--output", "-l", "--selector", "-c", "--container",
    }),
    "helm": frozenset({
        "-n", "--namespace", "--kube-context", "--kubeconfig", "--kube-apiserver",
        "--kube-token", "--kube-as-user", "--kube-as-group", "--kube-ca-file",
        "-f", "--values", "-o", "--output", "--repo", "--version",
    }),
    "terraform": frozenset({"-chdir", "-var", "-var-file", "-target", "-out", "-state"}),
    "pulumi": frozenset({"-C", "--cwd", "-s", "--stack", "-c", "--config"}),
    "docker": frozenset({"-H", "--host", "-c", "--context", "--config", "-l", "--log-level"}),
    "podman": frozenset({"-H", "--host", "-c", "--connection", "--url", "--identity", "--root", "--runroot"}),
    "npm": frozenset({"-C", "--prefix", "-w", "--workspace", "--registry", "--userconfig"}),
    "yarn": frozenset({"--cwd"}),
    "pnpm": frozenset({"-C", "--dir", "-F", "--filter"}),
    "cargo": frozenset({"-C", "--config", "--manifest-path", "-p", "--package"}),
    "uv": frozenset({"--directory", "--project", "--config-file", "--cache-dir"}),
    "poetry": frozenset({"-C", "--directory", "-P", "--project"}),
    "fly": frozenset({"-a", "--app", "-c", "--config", "-o", "--org", "-r", "--region"}),
    "flyctl": frozenset({"-a", "--app", "-c", "--config", "-o", "--org", "-r", "--region"}),
    "gh": frozenset({"-R", "--repo", "--hostname"}),
    "aws": frozenset({
        "--profile", "--region", "--endpoint-url", "--output", "--color",
        "--ca-bundle", "--cli-connect-timeout", "--cli-read-timeout", "--query",
    }),
    "gcloud": frozenset({
        "--project", "--account", "--configuration", "--format", "--impersonate-service-account",
        "--verbosity", "--billing-project", "--zone", "--region", "--filter",
    }),
    "az": frozenset({"--subscription", "-g", "--resource-group", "-n", "--name", "--query", "-o", "--output"}),
    "gsutil": frozenset({"-o", "-h", "-u"}),
    "s3cmd": frozenset({"-c", "--config", "--access_key", "--secret_key", "--region"}),
}
_CLOUD_READ_VERBS = frozenset({
    "describe", "list", "get", "show", "ls", "cat", "info", "status", "ssh", "scp", "create", "cp", "copy",
    "download", "upload", "help", "set", "unset", "start", "stop", "restart", "update", "patch",
})


def _split_cli_args(tokens: list[str], value_flags: frozenset[str]) -> tuple[list[str], list[str]]:
    rest, flags = [], []
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            rest.extend(tokens[i + 1 :])
            break
        if tok.startswith("-"):
            flags.append(tok)
            i += 2 if tok in value_flags else 1
            continue
        rest.append(tok)
        i += 1
    return rest, flags


def _cloud_action_matches(args: list[str], actions: set[str]) -> bool:
    for tok in args:
        word = tok.lower()
        if word in _CLOUD_READ_VERBS:
            return False
        if word in actions:
            return True
    return False


def _check_deploy_or_remote(tokens: list[str], segment: str) -> HighRiskMatch | None:
    cmd = Path(tokens[0]).name.lower().removesuffix(".exe")
    rest, flags = _split_cli_args(tokens, _DEPLOY_VALUE_FLAGS.get(cmd, frozenset()))
    sub = rest[0].lower() if rest else ""
    sub2 = rest[1].lower() if len(rest) > 1 else ""

    if cmd == "kubectl" and sub in {"apply", "delete", "replace", "patch", "rollout", "drain", "cordon"}:
        if sub == "rollout" and sub2 in {"status", "history"}:
            return None
        return HighRiskMatch("deploy_or_cluster_mutation", f"kubectl {sub} mutates cluster resources.", segment)
    if cmd == "helm" and sub in {"install", "upgrade", "uninstall", "delete", "rollback"}:
        return HighRiskMatch("deploy_or_cluster_mutation", f"helm {sub} mutates deployed releases.", segment)
    if cmd == "terraform" and sub in {"apply", "destroy", "import", "taint"}:
        return HighRiskMatch("infrastructure_mutation", f"terraform {sub} mutates infrastructure.", segment)
    if cmd == "pulumi" and sub in {"up", "destroy"}:
        return HighRiskMatch("infrastructure_mutation", f"pulumi {sub} mutates infrastructure.", segment)
    if cmd in {"docker", "podman"} and sub == "push":
        return HighRiskMatch("publish_or_deploy", f"{cmd} push publishes container images to a registry.", segment)
    if cmd in {"npm", "yarn", "pnpm", "cargo", "uv", "poetry"} and sub == "publish":
        return HighRiskMatch("publish_or_deploy", f"{cmd} publish publishes a package to a registry.", segment)
    if cmd == "twine" and sub == "upload":
        return HighRiskMatch("publish_or_deploy", "twine upload publishes a package to PyPI.", segment)
    if cmd in {"fly", "flyctl"} and sub in {"deploy", "destroy", "apps"} and (sub != "apps" or sub2 == "destroy"):
        return HighRiskMatch("publish_or_deploy", f"{cmd} {sub} deploys or destroys remote apps.", segment)
    if cmd == "vercel" and "--prod" in flags:
        return HighRiskMatch("publish_or_deploy", "vercel --prod deploys to production.", segment)
    if cmd == "netlify" and sub == "deploy" and "--prod" in flags:
        return HighRiskMatch("publish_or_deploy", "netlify deploy --prod deploys to production.", segment)
    if cmd == "gh" and ((sub == "release" and sub2 in {"create", "delete"}) or (sub == "repo" and sub2 == "delete")):
        return HighRiskMatch("remote_mutation", f"gh {sub} {sub2} mutates remote GitHub state.", segment)
    if cmd == "aws" and sub != "help" and (
        sub2.startswith(("delete-", "terminate-", "remove-", "purge-", "destroy-")) or sub2 in {"rm", "rb"}
    ):
        return HighRiskMatch("cloud_resource_delete", "AWS CLI command deletes or terminates cloud resources.", segment)
    if cmd == "gcloud" and _cloud_action_matches(rest, {"delete", "destroy"}):
        return HighRiskMatch("cloud_resource_delete", "gcloud command deletes cloud resources.", segment)
    if cmd == "az" and _cloud_action_matches(rest, {"delete", "purge"}):
        return HighRiskMatch("cloud_resource_delete", "Azure CLI command deletes cloud resources.", segment)
    if cmd in {"gsutil", "s3cmd"} and sub in {"rm", "rb", "del"}:
        return HighRiskMatch("cloud_resource_delete", f"{cmd} {sub} deletes remote storage objects.", segment)
    return None


def _invokes_db_cli(tokens: list[str]) -> bool:
    if not tokens:
        return False
    cmd = Path(tokens[0]).name.lower().removesuffix(".exe")
    if cmd in _DB_CLIS:
        return True
    if cmd in {"docker", "podman", "kubectl"}:
        lowered = [t.lower() for t in tokens[1:]]
        if "exec" in lowered:
            exec_idx = lowered.index("exec")
            for tok in tokens[1 + exec_idx + 1 :]:
                if tok.startswith("-"):
                    continue
                if Path(tok).name.lower().removesuffix(".exe") in _DB_CLIS:
                    return True
    return False


def _database_risk(statement: str) -> HighRiskMatch | None:
    if _SQL_DESTRUCTIVE.search(statement) or _SQL_DELETE_ALL.search(statement):
        return HighRiskMatch(
            "database_destruction",
            "Database/cache CLI receives a destructive statement (DROP/TRUNCATE/FLUSH/unfiltered DELETE).",
            statement.strip()[:200],
        )
    return None


def detect_high_risk_command(command: str, cwd: Path, workspace: Path) -> HighRiskMatch | None:
    """Inspect a shell command and return a HighRiskMatch if it needs explicit confirmation."""
    if not isinstance(command, str) or not command.strip():
        return None
    resolved_cwd = Path(cwd).resolve()
    resolved_ws = Path(workspace).resolve()
    for pipeline in _split_segments(command, split_pipes=False):
        segments = _split_segments(pipeline, split_pipes=True)
        tokenized = [(seg, _tokenize(seg)) for seg in segments]
        seen_downloader = False
        for _, tokens in tokenized:
            if not tokens:
                continue
            if seen_downloader and _executes_stdin_code(tokens):
                return HighRiskMatch(
                    "remote_script_pipe",
                    "Piping remote downloaded content directly into a shell/interpreter.",
                    pipeline.strip()[:200],
                )
            if Path(tokens[0]).name.lower().removesuffix(".exe") in _REMOTE_DOWNLOADERS:
                seen_downloader = True
        if any(_invokes_db_cli(toks) for _, toks in tokenized):
            if match := _database_risk(pipeline):
                return match
        for segment, tokens in tokenized:
            if not tokens:
                continue
            cmd = Path(tokens[0]).name.lower().removesuffix(".exe")
            if cmd == "git":
                if match := _check_git(tokens, segment):
                    return match
            if match := _check_recursive_delete(tokens, segment, resolved_cwd, resolved_ws):
                return match
            if match := _check_deploy_or_remote(tokens, segment):
                return match
    return None
