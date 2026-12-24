"""本地工作树检查与创建。净变化从唯一共同祖先算到 HEAD，未提交内容单列。"""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess


def require(ok, message):
    if not ok:
        raise ValueError(message)


def component(name):
    require(re.fullmatch(r'[\w][\w.-]*', name) and not name.endswith('.')
            and not re.match(r'(?i)^(con|nul|prn|aux|com\d|lpt\d)(\.|$)', name),
            f'目录名应为单个安全路径段，收到 {name!r}')
    return name


def git(repo, *args, binary=False):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    result = subprocess.run(
        ["git", "-C", str(repo), "--no-optional-locks", "-c", "core.fsmonitor=false",
         "-c", f"core.hooksPath={os.devnull}", *args],
        env=env, capture_output=True,
    )
    if result.returncode:
        raise ValueError(result.stderr.decode("utf-8", "replace").strip()
                         or f"git {args[0]} 执行失败")
    if binary:
        return result.stdout
    return result.stdout.decode("utf-8", "surrogateescape")


def commit(repo, ref):
    if not ref or ref.startswith("-"):
        raise ValueError("基线引用无效")
    return git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").strip()


def changes(tree, *refs):
    # -z preserves tabs, newlines and non-ASCII paths. Compare A+D even for renames.
    data = git(tree, 'diff', '--no-ext-diff', '--no-textconv', '--no-renames',
               '--name-status', '-z', *refs, '--', binary=True).split(b'\0')[:-1]
    return [[os.fsdecode(s), os.fsdecode(p)] for s, p in zip(data[::2], data[1::2])]


def inspect(repo, base=None):
    root = git(repo, "rev-parse", "--show-toplevel").rstrip("\n")
    trees = git(repo, "worktree", "list", "--porcelain", "-z")
    status = git(repo, "status", "--porcelain=v2", "--branch", "--no-ahead-behind",
                 "--no-renames", "--untracked-files=all", "--ignore-submodules=none", "-z")
    headers = {}
    local_changes = {"staged": [], "unstaged": [], "untracked": [], "conflicts": []}
    for row in status.split("\0"):
        if row.startswith("# "):
            key, value = row[2:].split(" ", 1)
            headers[key] = value
        elif row.startswith("1 "):
            path = row.split(" ", 8)[8]
            if row[2] != ".":
                local_changes["staged"].append(path)
            if row[3] != ".":
                local_changes["unstaged"].append(path)
        elif row.startswith("? "):
            local_changes["untracked"].append(row[2:])
        elif row.startswith("u "):
            local_changes["conflicts"].append(row.split(" ", 10)[10])
        elif row:
            raise ValueError("无法识别 Git 状态记录")

    head = headers["branch.oid"]
    branch = headers["branch.head"]
    report = {
        "path": root,
        "worktrees": [row[9:] for row in trees.split("\0") if row.startswith("worktree ")],
        "branch": None if branch == "(detached)" else branch,
        "head": None if head == "(initial)" else head,
        "dirty": any(local_changes.values()),
        "changes": local_changes,
    }
    if base is not None:
        if not report["head"]:
            raise ValueError("当前分支尚无提交，无法比较基线")
        revision = commit(repo, base)
        ancestors = git(repo, "merge-base", "--all", revision, head).splitlines()
        if len(ancestors) != 1:
            raise ValueError("需要唯一共同祖先才能计算净变化")
        report["base"] = {"ref": base, "commit": revision, "mergeBase": ancestors[0]}
        report["netDiff"] = [{"status": code, "path": path}
                             for code, path in changes(repo, ancestors[0], head)]
    return report


def new(repo, path, branch, base):
    if path.is_symlink() or path.exists():
        raise ValueError("目标路径已存在")
    path = path.resolve()
    if any(part.lower() == ".git" for part in path.parts):
        raise ValueError("目标路径不能位于 .git 目录内")
    if branch.startswith("-") or git(repo, "check-ref-format", "--branch", branch).strip() != branch:
        raise ValueError("请指定有效的新分支名")
    revision = commit(repo, base)
    git(repo, "worktree", "add", "-b", branch, "--", str(path), revision)
    return {"path": str(path), "branch": branch, "head": revision, "base": base}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("inspect", help="查看工作树和未提交变化")
    check.add_argument("repo", type=Path)
    check.add_argument("--base", metavar="REF", help="比较本地已有基线")
    create = commands.add_parser("new", help="从本地基线创建新分支和工作树")
    create.add_argument("repo", type=Path)
    create.add_argument("path", type=Path)
    create.add_argument("branch")
    create.add_argument("--base", metavar="REF", required=True)
    args = parser.parse_args()
    try:
        if args.command == "inspect":
            report = inspect(args.repo, args.base)
        else:
            report = new(args.repo, args.path, args.branch, args.base)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
