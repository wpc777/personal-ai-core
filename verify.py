"""定向执行 Maven、核对 Surefire 凭据，或用本地测试类路径运行独立样例。"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile

from local_state import exclusive
from worktree import changes, commit, component, git, require

OUTPUT = Path(__file__).resolve().parent/'.local/evaluations/verify'


def build_lock(repo):
    # -am may also write dependency modules. All callers share a key regardless of --out.
    key = hashlib.sha256(os.fsencode(os.path.normcase(repo))).hexdigest()
    return exclusive(OUTPUT/'.locks'/(key+'.lock'))


def run_directory(parent, prefix, batch=None):
    # Windows 沙箱中 Python 3.13 的 mkdtemp 会设置阻止后续访问的独立 ACL。
    suffix = component(batch) if batch is not None else uuid.uuid4().hex[:12]
    directory = parent.resolve()/f'{prefix}-{suffix}'
    try:
        directory.mkdir(parents=True)
    except FileExistsError as exc:
        raise ValueError(f'该批次已占用，请核对日志和凭据：{directory}') from exc
    return directory


def digest(path):
    checksum = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            checksum.update(block)
    return checksum.hexdigest()


def snapshot(repo):
    require((repo/'.git').exists(), f'请指定 Git 工作树根目录：{repo}')
    data = git(repo, '--no-optional-locks', 'status', '--porcelain=v2', '--branch',
               '--no-renames', '--untracked-files=all', '--ignore-submodules=none', '-z', binary=True)
    meta = dict(repo=str(repo))
    paths = []
    fingerprint = hashlib.sha256()
    for row in data.split(b'\0'):
        if row.startswith(b'# branch.oid '):
            meta['head'] = row.split()[-1].decode()
        elif row.startswith(b'# branch.head '):
            meta['branch'] = os.fsdecode(row.split(b' ', 2)[2])
        elif row and not row.startswith(b'# '):
            require(row.startswith((b'1 ', b'? ')), '有未解决的冲突或未知 Git 记录')
            if row.startswith(b'1 '):
                fields = row.split(b' ', 8)
                require(fields[2] == b'N...', '子模块有改动，需单独验证')
                name = fields[8]
            else:
                name = row[2:]
            path = repo/os.fsdecode(name)
            paths.append(path)
            # 状态行含暂存对象，另计工作区和未跟踪文件的实际内容。
            fingerprint.update(row + b'\0')
            if path.is_symlink():
                fingerprint.update(b'link:' + os.fsencode(os.readlink(path)))
            elif path.is_file():
                fingerprint.update(digest(path).encode())
            else:
                require(not path.exists(), f'无法记录变更：{path}')
            fingerprint.update(b'\0')
    require(meta.get('head') not in (None, '(initial)'), '找不到 HEAD')
    return dict(meta, fingerprint=fingerprint.hexdigest(), changed=len(paths)), paths


def diagnose(log):
    stat = log.stat()
    with log.open('rb') as stream:
        stream.seek(max(0, stat.st_size - 65536))
        raw = stream.read()
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        text = raw.decode('mbcs' if os.name == 'nt' else 'utf-8', 'replace')
    lines = [line.strip()[:300] for line in re.sub(r'\x1b\[[\d;]*m', '', text).splitlines() if line.strip()]
    errors = [line for line in lines if re.search(r'\[(ERROR|FATAL)\]|Caused by:|Exception:|BUILD FAILURE', line)]
    return dict(bytes=stat.st_size, quietSeconds=max(0, int(time.time() - stat.st_mtime)),
                lines=list(dict.fromkeys(errors))[:6] or lines[-4:] or ['暂无输出，阶段未知'])


def reports(module):
    return {p: p.stat().st_mtime_ns for p in (module/'target/surefire-reports').glob('TEST-*.xml')}


def summarize(files, tests, expect):
    totals = dict(tests=0, failures=0, errors=0, skipped=0)
    missing = set(tests)
    matched = 0
    for file in files:
        suite = ET.parse(file).getroot()
        require(suite.tag == 'testsuite', f'无法识别 Surefire 报告：{file}')
        cases = suite.findall('testcase')
        counts = dict(tests=len(cases), failures=len(suite.findall('testcase/failure')),
                      errors=len(suite.findall('testcase/error')), skipped=len(suite.findall('testcase/skipped')))
        for key, number in counts.items():
            require(int(suite.get(key, number)) == number, f'{file.name} 的 {key} 与明细不符')
            totals[key] += number
        for case in cases:
            if any(case.find(tag) is not None for tag in ('skipped', 'failure', 'error')):
                continue
            cls = case.get('classname') or suite.get('name')
            require(cls and case.get('name'), f'{file.name} 缺少用例类名或方法名')
            method = re.split(r'[\[(]', case.get('name', ''), 1)[0]
            short = cls.rsplit('.', 1)[-1]
            selectors = {cls, short, f'{cls}#{method}', f'{short}#{method}'}
            if not selectors.isdisjoint(tests):
                matched += 1
                missing.difference_update(selectors)
    return dict(totals, matched=matched, missing=sorted(missing), expected=expect)


def check_receipt(file, current):
    record = json.loads(file.read_text(encoding='utf-8'))
    require(record['status'] == 'passed' and record['exitCode'] == 0, '该次验证未通过')
    require(record['input'] == current, '工作树、分支、HEAD 或本地变更已变化')
    for path, checksum in record['evidence'].items():
        require(digest(Path(path)) == checksum, f'凭据内容已变化：{path}')
    return record


def run_step(record, cwd, command):
    record['commands'].append(command)
    record['exitCode'] = None
    with open(record['log'], 'ab') as log:
        code = subprocess.run(command, cwd=cwd, stdout=log, stderr=subprocess.STDOUT).returncode
    record['exitCode'] = code
    return code


def maven(args, record, paths):
    repo = args.repo
    module = (repo/args.module).resolve()
    relative = module.relative_to(repo).as_posix()
    require((module/'pom.xml').is_file() and (repo/'pom.xml').is_file(), '仓库和目标模块均需要 pom.xml')
    require(re.fullmatch(r'[\w./ -]+', relative) and not relative.startswith('-'), '请指定单个模块目录')
    executable = shutil.which(args.mvn)
    require(executable, f'找不到 Maven：{args.mvn}')
    command = [str(Path(executable).absolute()), '-B']
    if args.offline:
        command.append('-o')
    command += ['-N'] if module == repo else ['-pl', relative]
    record['module'] = relative
    if args.action == 'spotless':
        if args.base:
            record['base'] = commit(repo, args.base)
            paths += [repo/name for _, name in changes(repo, record['base'])]
        files = sorted({p for p in paths if p.is_relative_to(module) and p.suffix == '.java' and p.is_file()})
        require(files, '模块内无改动的 Java 文件，未运行 Spotless')
        record['files'] = [str(p.relative_to(repo)) for p in files]
        # Spotless 用逗号分隔绝对路径正则。编码特殊字符，避免经过 mvn.cmd 时被解释。
        patterns = [re.sub(r'[^a-zA-Z0-9_:/-]', lambda m: rf'\x{{{ord(m[0]):x}}}', str(p)) for p in files]
        command += ['-DspotlessFiles=' + ','.join(patterns), 'spotless:check']
        require(os.name != 'nt' or len(subprocess.list2cmdline(command)) < 8000, '命令过长，请按模块缩小范围')
        run_step(record, repo, command)
        return

    tests = args.tests.split(',')
    require(all(re.fullmatch(r'[\w$]+(?:\.[\w$]+)*(?:#[\w$]+)?', t) for t in tests),
            '用逗号分隔具体类名或 类名#方法名')
    require(args.expect is None or args.expect > 0, '预期用例数须为正数')
    record['tests'] = tests
    if module != repo:
        command.append('-am')
    command += ['-Dtest=' + args.tests, '-DfailIfNoTests=false', '-Dsurefire.failIfNoSpecifiedTests=false', 'test']
    before = reports(module)
    start = time.time_ns()
    code = run_step(record, repo, command)
    after = reports(module)
    fresh = [p for p, stamp in after.items() if stamp >= start and stamp != before.get(p)]
    record['ignoredReports'] = len(after) - len(fresh)
    record['reports'] = [str(p) for p in fresh]
    record['evidence'].update({str(p): digest(p) for p in fresh})
    summary = record['summary'] = summarize(fresh, tests, args.expect)
    if code:
        return
    require(summary['tests'], '无本次实际执行的用例，请核对模块、选择器和报告时间')
    require(not any(summary[k] for k in ('failures', 'errors', 'skipped', 'missing')), '有失败、跳过或未覆盖的用例')
    require(args.expect is None or summary['matched'] == args.expect, '命中的用例数与预期不符')


def sample(args, record, directory):
    source = args.source.resolve(strict=True)
    require(source.suffix == '.java', '样例需要一个 .java 文件')
    main = args.main or source.stem
    require(re.fullmatch(r'[\w$]+(?:\.[\w$]+)*', main), '请指定样例完整类名')
    report = args.report.resolve(strict=True)
    if report.suffix == '.json':
        previous = check_receipt(report, record['input'])
        require(previous['action'] == 'test', '请指定定向测试凭据')
        report = Path(previous['reports'][0])
    require(report.is_relative_to(args.repo) and report.parent.name == 'surefire-reports',
            '请使用该工作树的 Surefire 报告')
    record['evidence'].update({str(p): digest(p) for p in (source, report)})
    props = {p.get('name'): p.get('value') for p in ET.parse(report).findall('properties/property')}
    classpath = props.get('surefire.test.class.path') or props.get('java.class.path')
    require(classpath, '报告缺少测试 classpath')
    entries = [Path(item) for item in classpath.split(os.pathsep) if item]
    target = report.parent.parent
    outputs = [target/'classes', target/'test-classes']
    require(all(p.is_absolute() for p in entries) and any(p in entries and p.is_dir() for p in outputs),
            '报告中的编译目录缺失或与本工作树不符')
    jdk = args.jdk or os.environ.get('JAVA_HOME')
    javac, java = [shutil.which(str(Path(jdk).absolute()/'bin'/tool) if jdk else tool) for tool in ('javac', 'java')]
    require(javac and java, '需要完整 JDK，可传 --jdk')
    work = directory/'sample'
    work.mkdir()
    try:
        # JDK 8 的 java 不支持 @文件。javac 读 UTF-8 参数文件，运行时由 JAR 清单展开长路径。
        cp = os.pathsep.join(p.as_posix() for p in entries)
        require(not re.search(r'["\r\n]', cp), '类路径含非法字符')
        (work/'args.txt').write_text(f'-classpath "{cp}"', encoding='utf-8')
        header = 'Class-Path: ' + ' '.join(p.as_uri() + ('/' if p.is_dir() else '') for p in entries)
        folded = '\r\n '.join(header[i:i+68] for i in range(0, len(header), 68))
        with zipfile.ZipFile(work/'cp.jar', 'w') as jar:
            jar.writestr('META-INF/MANIFEST.MF', 'Manifest-Version: 1.0\r\n' + folded + '\r\n\r\n')
        if run_step(record, work, [javac, '-J-Dfile.encoding=UTF-8', '-proc:none', '-encoding', 'UTF-8',
                                    '@args.txt', '-d', '.', str(source)]):
            return
        require((work/(main.replace('.', '/') + '.class')).is_file(), '样例未编译出指定主类')
        run_step(record, work, [java, '-Dfile.encoding=UTF-8', '-cp', '.' + os.pathsep + 'cp.jar', main])
    finally:
        shutil.rmtree(work)


def execute(args):
    state, paths = snapshot(args.repo)
    if args.action == 'report':
        return check_receipt(args.receipt, state)
    directory = run_directory(args.out, args.action, args.batch)
    log = directory/'build.log'
    file = directory/'receipt.json'
    print(f'日志 {log}', file=sys.stderr, flush=True)
    record = dict(action=args.action, input=state, started=datetime.now(timezone.utc).isoformat(),
                  log=str(log), receipt=str(file), commands=[], exitCode=None, evidence={}, status='failed')
    started = time.monotonic()
    try:
        if args.action == 'sample':
            sample(args, record, directory)
        else:
            maven(args, record, paths)
        require(record['exitCode'] == 0, f"子进程退出码 {record['exitCode']}")
        require(snapshot(args.repo)[0] == state, '运行期间代码或 HEAD 已变化')
        record['status'] = 'passed'
    except (ValueError, OSError, ET.ParseError) as exc:
        record['error'] = str(exc)
    record['seconds'] = round(time.monotonic() - started, 3)
    if log.exists():
        record['evidence'][str(log)] = digest(log)
        if record['status'] != 'passed' or args.action == 'sample':
            record['diagnosis'] = diagnose(log)
    file.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
    return record


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('diagnose', help='提取构建日志中的异常或尾部').add_argument('log', type=Path)
    for action in ('test', 'spotless', 'sample', 'report'):
        sub = actions.add_parser(action)
        sub.add_argument('--repo', type=Path, required=True)
        if action == 'report':
            sub.add_argument('receipt', type=Path)
            continue
        sub.add_argument('--out', type=Path, default=OUTPUT)
        sub.add_argument('--batch', help='为本次验证命名，同一输出目录同一动作的同名批次只启动一次')
        if action == 'sample':
            sub.add_argument('--report', type=Path, required=True)
            sub.add_argument('--source', type=Path, required=True)
            sub.add_argument('--main')
            sub.add_argument('--jdk', type=Path)
            continue
        sub.add_argument('--module', default='.')
        sub.add_argument('--mvn', default='mvn')
        sub.add_argument('--offline', action='store_true')
        if action == 'test':
            sub.add_argument('--tests', required=True)
            sub.add_argument('--expect', type=int)
        else:
            sub.add_argument('--base')
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    if args.action == 'diagnose':
        print(json.dumps(diagnose(args.log), ensure_ascii=False))
        return 0
    args.repo = args.repo.resolve(strict=True)
    with build_lock(args.repo):
        result = execute(args)
    print(json.dumps({k: v for k, v in result.items() if k not in ('evidence', 'commands', 'reports')},
                     ensure_ascii=False))
    return 0 if result['status'] == 'passed' else result['exitCode'] or 1


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, ET.ParseError) as error:
        sys.exit(str(error))
