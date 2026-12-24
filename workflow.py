"""按任务和批次接续本地检查或外部执行者的工作。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from graphlib import TopologicalSorter
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

import contract
from local_state import exclusive, save_json as write
import verify
from worktree import component, git, require

TOOLS = Path(__file__).resolve().parent
PYTHON = [sys.executable, '-B', '-X', 'utf8']
KINDS = {'verify', 'check', 'wait', 'next'}
THREAD = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
ACTIVE = {'starting', 'running', 'blocked'}


def tasks_root(root):
    # 个人库的关联工作树共享主目录的现场。独立副本仍可脱离 Git 使用。
    if (root/'.git').is_file():
        common = Path(git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir').rstrip('\n'))
        if common.name == '.git':
            root = common.parent
    return root/'.local/tasks'


def now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def read(path):
    value = json.loads(path.read_text(encoding='utf-8-sig'))
    require(isinstance(value, dict), f'记录格式异常 {path}')
    return value


def current_run(task):
    return task/'runs'/component(read(task/'current.json')['batch'])


def receipt(task, run):
    state = read(run/'receipt.json')
    require(state['batch'] == run.name and state['task'] == task.name, '任务目录与回执不一致')
    return state


def followup(run):
    path = run/'followup.json'
    return read(path) if path.is_file() else {}


def verify_args(args):
    allowed = {'--repo', '--module', '--tests', '--expect', '--offline', '--base',
               '--source', '--main', '--report'}
    require(args[0] in ('test', 'spotless', 'sample', 'report')
            and all(a in allowed for a in args if a.startswith('-')), '请使用完整的本地验证选项')
    parsed = verify.parse_args(args)
    require(parsed.repo.is_absolute(), '--repo 需要工作树绝对路径')
    return parsed


def read_plan(task):
    plan = json.loads((task/'plan.json').read_text(encoding='utf-8-sig'),
                      object_pairs_hook=contract.unique_object)
    require(isinstance(plan, dict) and plan, '请提供行动清单')
    require(len({name.casefold() for name in plan}) == len(plan), '步骤名不能只差大小写')
    for name, step in plan.items():
        component(name)
        require(isinstance(step, dict) and len(step.keys() & KINDS) == 1
                and step.keys() <= KINDS | {'after', 'prepare', 'timeout'}, f'{name} 的动作或字段无效')
        after = step.get('after', [])
        require(isinstance(after, list) and all(k in plan and 'next' not in plan[k] for k in after),
                f'{name} 的前置步骤不存在或需要由会话接手')
        for key in ('prepare', 'next', 'wait'):
            if key in step:
                require(isinstance(step[key], str) and step[key].strip(), f'{name} 的 {key} 不能为空')
        if 'wait' in step:
            component(step['wait'])
            require('timeout' in step, f'{name} 需要等待上限秒数')
        if 'timeout' in step:
            require(type(step['timeout']) is int and step['timeout'] > 0, '超时秒数需为正整数')
        if 'verify' in step or 'check' in step:
            args = step.get('verify', step.get('check'))
            require(isinstance(args, list) and args and all(isinstance(a, str) and a for a in args),
                    f'{name} 需要参数列表')
            if 'verify' in step:
                parsed = verify_args(args)
                reference = str(parsed.report) if parsed.action == 'sample' else None
            else:
                require(len(args) >= 2 and all(not a.startswith('-') for a in args[:2]),
                        'check 前两项为期望与实际 JSON 文件')
                require('--help' not in args and '-h' not in args, '请提供校验参数')
                contract.arguments(['check', *args])
                reference = args[1]
            for item in args:
                if item.startswith('@'):
                    require(item == reference and item[1:] in after, f'{item} 引用无效或未列入 {name} 的 after')
                    if 'verify' in step:
                        require('verify' in plan[item[1:]], '样例需要定向验证凭据')
    graph = {name: step.get('after', []) for name, step in plan.items()}
    TopologicalSorter(graph).prepare()
    return plan


def overview(plan, steps):
    ready, waiting, prepare, handoff = [], {}, {}, {}
    for name, step in plan.items():
        if name in steps:
            continue
        missing = [key for key in step.get('after', []) if steps.get(key, {}).get('status') != 'passed']
        if missing:
            waiting[name] = missing
        elif 'next' in step:
            handoff[name] = step['next']
        else:
            ready.append(name)
        if 'prepare' in step:
            prepare[name] = step['prepare']
    return dict(ready=ready, waiting=waiting, prepare=prepare, handoff=handoff)


def inputs(task, plan):
    files = {task/'plan.json'}
    repos = {}
    for step in plan.values():
        if 'check' in step:
            files.add(task/step['check'][0])
        if 'verify' in step:
            args = verify_args(step['verify'])
            repo = args.repo.resolve(strict=True)
            if str(repo) not in repos:
                repos[str(repo)] = verify.snapshot(repo)[0]
            if args.action == 'sample':
                files.add(task/args.source)
                if not str(args.report).startswith('@'):
                    files.add(task/args.report)
    return dict(files={str(p): verify.digest(p) for p in files}, repos=repos)


def invalid_reason(task, state, full=False):
    run = task/'runs'/state['batch']
    if (run/'cancelled').exists():
        return 'cancelled'
    if current_run(task) != run:
        return 'superseded'
    if 'executor' in state:
        return None
    try:
        files = state['inputs']['files']
        plan = task/'plan.json'
        if not plan.is_file() or verify.digest(plan) != files[str(plan)]:
            return 'plan-changed'
        if not full:
            return None
        for file, checksum in files.items():
            if Path(file) != plan:
                require(verify.digest(Path(file)) == checksum, f'输入已变化 {file}')
        repos = state['inputs']['repos']
        for repo, before in repos.items():
            require(verify.snapshot(Path(repo))[0] == before, f'工作树已变化 {repo}')
        for step in state['steps'].values():
            if step['status'] != 'passed':
                continue
            for file, checksum in step['evidence'].items():
                require(verify.digest(Path(file)) == checksum, f'凭据已变化 {file}')
            if 'repo' in step:
                verify.check_receipt(Path(step['receipt']), repos[step['repo']])
    except (OSError, ValueError, KeyError) as error:
        return str(error)
    return None


def start_step(task, run, name, step, steps):
    item = dict(started=now(), status='running')
    if 'wait' in step:
        item['output'] = str(run/'events'/step['wait'])
        return item, None

    folder = run/'steps'/name
    folder.mkdir()
    if 'check' in step:
        expected, actual, *options = step['check']
        if actual.startswith('@'):
            actual = steps[actual[1:]]['output']
        actual = (task/actual).resolve(strict=True)
        item['evidence'] = {str(actual): verify.digest(actual)}
        command = [*PYTHON, str(TOOLS/'contract.py'), 'check', expected, str(actual), *options]
        item['output'] = str(folder/'result.json')
    else:
        args = [steps[a[1:]]['receipt'] if a.startswith('@') else a for a in step['verify']]
        parsed = verify_args(args)
        item['repo'] = str(parsed.repo.resolve(strict=True))
        if parsed.action == 'report':
            receipt = task/parsed.receipt
        else:
            args += ['--out', str(folder), '--batch', 'run']
            receipt = folder/(parsed.action+'-run')/'receipt.json'
        item.update(receipt=str(receipt), output=str(receipt.parent/'build.log'))
        command = [*PYTHON, str(TOOLS/'verify.py'), *args]
    with (folder/'result.json').open('wb') as out, (folder/'stderr.log').open('wb') as err:
        proc = subprocess.Popen(command, cwd=task, stdout=out, stderr=err, stdin=subprocess.DEVNULL)
    item['pid'] = proc.pid
    return item, proc


def finish_step(item, proc, expired):
    if proc:
        code = proc.poll()
        finished = code is not None
    else:
        finished = Path(item['output']).is_file()
        code = 0 if finished else None
    if not finished and not expired:
        return False
    item.update(finished=now(), exitCode=code)
    if code is None:
        item['status'] = 'timeout'
    elif code:
        item['status'] = 'failed'
    else:
        file = item.get('receipt', item['output'])
        item.setdefault('evidence', {})[file] = verify.digest(Path(file))
        item['status'] = 'passed'
    return True


def notify(task, state, reason):
    if not state.get('thread'):
        return
    try:
        enqueue(task, state, reason)
    except (OSError, ValueError, KeyError, TypeError) as error:
        # 投递记录本身也可能无法落盘，已经保存的执行结果仍然有效。
        print(f'投递未确认，请通过任务记录接续 {error}', file=sys.stderr)


def enqueue(task, state, reason):
    target = state.get('thread')
    run = task/'runs'/state['batch']
    queue = run/'queue.json'
    if queue.exists() or invalid_reason(task, state) or followup(run).get('claimedBy'):
        return
    # 投递开始即占位。中途退出或 resume 报警均有可能已入队，不能自动重发。
    record = dict(thread=target, started=now(), reason=reason, status='unconfirmed')
    write(queue, record)
    message = (f"任务 {task.name} {state['batch']} {reason}。"
               f"请用 python -B -X utf8 \"{TOOLS/'workflow.py'}\" --tasks-dir \"{task.parent}\" "
               f"check {task.name} {state['batch']} 复核凭据和接手记录，按当前授权和停止点接续。")
    try:
        result = subprocess.run(['codex', 'queue', '--thread', target, '--message', message, '--resume'],
                                capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
        record['exitCode'] = result.returncode
        output = result.stdout.decode('utf-8', 'replace')
        match = re.search(r'Queued message ([\w-]+) for thread ' + re.escape(target), output)
        if match:
            record.update(status='queued', messageId=match[1])
        if result.stderr:
            (run/'queue.log').write_bytes(result.stderr)
    except (OSError, subprocess.TimeoutExpired) as error:
        record['error'] = str(error)
    write(queue, dict(record, returned=now()))


def execute(task, run, state, callbacks):
    plan = state['plan']
    steps = state['steps']
    active = {}
    state.update(status='running', pid=os.getpid())
    write(run/'receipt.json', state)
    changed = True
    alert = None
    while True:
        for name, (proc, deadline) in list(active.items()):
            item = steps[name]
            try:
                if not finish_step(item, proc, deadline is not None and time.monotonic() >= deadline):
                    continue
            except OSError as error:
                item.update(status='failed', error=str(error), finished=now())
            del active[name]
            changed = True

        # 等待中只看取消和方案版本。启动后继和汇总前再核对工作树与凭据。
        ready = overview(plan, steps)['ready'] if changed else []
        reason = invalid_reason(task, state, full=not active or bool(ready))
        if reason:
            state.update(status='stale', reason=reason)
            break
        if not changed:
            time.sleep(0.5)
            continue
        busy = {steps[name].get('repo') for name in active}
        for name in ready:
            step = plan[name]
            try:
                if 'verify' in step and str(verify_args(step['verify']).repo.resolve()) in busy:
                    continue
                item, proc = start_step(task, run, name, step, steps)
                steps[name] = item
                busy.add(item.get('repo'))
                deadline = time.monotonic() + step['timeout'] if 'timeout' in step else None
                active[name] = proc, deadline
            except (OSError, ValueError, KeyError) as error:
                steps[name] = dict(status='failed', error=str(error), finished=now())

        first_error = next((k for k, v in steps.items() if v['status'] in ('failed', 'timeout')), None)
        if not active:
            state['status'] = 'failed' if first_error else 'passed'
            break
        write(run/'receipt.json', state)
        if first_error and alert is None:
            alert = callbacks.submit(notify, task, state, f"{first_error} {steps[first_error]['status']}")
        changed = False
    state['finished'] = now()
    write(run/'receipt.json', state)
    if alert is None:
        notify(task, state, state['status'])
    else:
        alert.result()


def worker(task, run):
    with exclusive(run/'worker.lock'):
        state = receipt(task, run)
        require(state['status'] == 'starting', '该批次已有执行记录')
        try:
            with ThreadPoolExecutor(max_workers=1) as callbacks:
                execute(task, run, state, callbacks)
        except Exception as error:
            state.update(status='failed', error=str(error), finished=now())
            write(run/'receipt.json', state)
            notify(task, state, 'failed')
            raise


def describe(task, run, state):
    result = dict(task=task.name, batch=run.name, receipt=str(run/'receipt.json'))
    for key in ('goal', 'by', 'executor', 'to', 'started', 'finished', 'pid'):
        if state.get(key):
            result[key] = state[key]
    if state.get('thread'):
        result['to'] = state['thread']
    context = task.parent/(task.name+'.md')
    if context.is_file():
        result['context'] = str(context)
    if (run/'queue.json').exists():
        try:
            queue = read(run/'queue.json')
            require(queue.get('status') in ('queued', 'unconfirmed'), '投递记录缺少有效状态')
            result['queue'] = queue
        except (OSError, ValueError) as error:
            result['queue'] = dict(status='unconfirmed', error=str(error))
    return result


def summary(task, run):
    state = receipt(task, run)
    result = describe(task, run, state)
    result.update(followup(run))
    result['steps'] = {k: v['status'] for k, v in state['steps'].items()}
    if 'report' in state:
        result['report'] = state['report']
    reason = invalid_reason(task, state, full=True)
    result['status'] = state['status']
    if reason:
        result['status'] = 'cancelled' if reason == 'cancelled' else 'stale'
        result['reason'] = reason
    elif state.get('reason') or state.get('error'):
        result['reason'] = state.get('reason') or state['error']
    elif 'plan' in state and state['status'] != 'stale' and 'handledAt' not in result:
        result.update(overview(state['plan'], state['steps']))
    return result


def list_tasks(root, *, name=None, actor=None, include_all=False):
    rows = []
    for current in sorted(root.glob('*/current.json')):
        task = current.parent
        if name and name != task.name:
            continue
        try:
            run = current_run(task)
            progress = followup(run)
            cancelled = (run/'cancelled').exists()
            if not include_all and ('handledAt' in progress or cancelled):
                continue
            state = receipt(task, run)
            row = describe(task, run, state)
            # 列举时不逐个扫描工作树。只有 check 和接手时复核证据。
            row['recordedStatus'] = 'cancelled' if cancelled else state['status']
            if 'queue' in row:
                row['queue'] = row['queue']['status']
            for key in ('claimedBy', 'handledAt'):
                if key in progress:
                    row[key] = progress[key]
            if actor and actor not in (row.get(k) for k in ('by', 'executor', 'to', 'claimedBy')):
                continue
            rows.append(row)
        except (OSError, ValueError, KeyError, TypeError) as error:
            rows.append(dict(task=task.name, recordedStatus='unreadable', reason=str(error)))
    if include_all and not actor:
        for context in sorted(root.glob('*.md')):
            if (not name or name == context.stem) and not (root/context.stem/'current.json').exists():
                rows.append(dict(task=context.stem, context=str(context)))
    return rows


def reserve(task, run, state):
    with exclusive(task/'control.lock'):
        current = task/'current.json'
        if current.exists():
            previous = current_run(task)
            if not (previous/'cancelled').exists():
                require(receipt(task, previous)['status'] not in ACTIVE,
                        '请先核对在途批次，改案可用 cancel')
                progress = followup(previous)
                require(not progress.get('claimedBy') or progress.get('handledAt'),
                        '上一批次已有人接手，请先核对处理结果')
        require(not run.exists(), '批次已存在，请用 status 查凭据')
        run.mkdir(parents=True)
        if 'plan' in state:
            (run/'events').mkdir()
            (run/'steps').mkdir()
        write(run/'receipt.json', state)
        write(current, dict(batch=run.name))


def begin(task, run, thread, *, background=False, goal=None, by=None, executor=None, to=None):
    if thread:
        require(re.fullmatch(THREAD, thread) and shutil.which('codex'), '请核对目标会话和本机 codex 命令')
    state = dict(task=task.name, batch=run.name, thread=thread, started=now(), steps={},
                 goal=goal, by=by, to=to or thread or by)
    if executor:
        require(goal, '登记外部执行者时请用 --goal 给出交付目标')
        state.update(status='running', executor=executor)
        reserve(task, run, state)
        return summary(task, run)

    plan = read_plan(task)
    captured = inputs(task, plan)
    require(plan == read_plan(task), '清单已变化')
    state.update(status='starting', plan=plan, inputs=captured)
    reserve(task, run, state)
    if background or thread:
        options = {'start_new_session': True}
        if os.name == 'nt':
            options = {'creationflags': subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
        cmd = [*PYTHON, str(TOOLS/'workflow.py'), '--tasks-dir', str(task.parent), '_worker', task.name, run.name]
        try:
            with (run/'worker.log').open('wb') as log:
                process = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log,
                                           stderr=subprocess.STDOUT, **options)
        except OSError as error:
            write(run/'receipt.json', dict(state, status='failed', error=str(error), finished=now()))
            raise
        return dict(task=task.name, batch=run.name, pid=process.pid, thread=thread, receipt=str(run/'receipt.json'))
    worker(task, run)
    return summary(task, run)


def update_report(state, status, note):
    require('executor' in state, '本地清单的执行结果由工作进程记录')
    require(note, '请用 --note 给出进展、阻塞原因或结果凭据')
    if state['status'] == status and state.get('report') == note:
        return False
    require(state['status'] in ACTIVE, '执行已结束，请核对回执')
    state.update(status=status, report=note, updated=now())
    if status not in ACTIVE:
        state['finished'] = state['updated']
    return True


def update_followup(task, run, state, args):
    # 与执行进程分开写，避免它在保存步骤时覆盖接手人和补充材料。
    progress = followup(run)
    owner = progress.get('claimedBy')
    if 'handledAt' in progress:
        require(owner == args.handled and args.note == progress['outcome'], '已有处理记录，请复用回执')
        return False
    actor = args.claim or args.handled
    if actor:
        require(not args.claim or not args.note, '补充材料请单独用 --note')
        require(state['status'] in ('passed', 'failed', 'completed'), '等最终结果到达后再接手')
        require(not owner or owner == actor, f'已由 {owner} 接手')
        if owner and args.claim:
            return False
        if not owner:
            reason = invalid_reason(task, state, full=True)
            require(not reason, f'批次已失效 {reason}')
            progress.update(claimedBy=actor, claimedAt=now())
        if args.handled:
            require(args.note, '请用 --note 记录实际处理结果或凭据')
            progress.update(handledAt=now(), outcome=args.note)
    elif args.release:
        require(owner == args.release and not args.note, '请核对原接手人和外部操作回执后再交回')
        del progress['claimedBy'], progress['claimedAt']
    else:
        require(args.note, '请提供补充内容或处理动作')
        notes = progress.setdefault('notes', [])
        if notes and notes[-1]['text'] == args.note:
            return False
        notes.append(dict(at=now(), text=args.note))
    write(run/'followup.json', progress)
    return True


def update(task, run, args):
    require((run/'receipt.json').is_file(), '请核对任务和批次')
    with exclusive(task/'control.lock'):
        require(current_run(task) == run, '旧批次只供查证')
        state = receipt(task, run)
        if args.action == 'cancel':
            require('handledAt' not in followup(run), '该批次已有处理记录')
            (run/'cancelled').touch(exist_ok=True)
            return summary(task, run)
        require(not (run/'cancelled').exists(), '该批次已取消')
        if args.status:
            changed = update_report(state, args.status, args.note)
            if changed:
                write(run/'receipt.json', state)
        else:
            changed = update_followup(task, run, state, args)
    if changed and args.status and state['status'] not in ACTIVE:
        notify(task, state, state['status'])
    return dict(task=task.name, batch=run.name, changed=changed)


def nonempty(value):
    require(value.strip(), '参数不能为空')
    return value.strip()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tasks-dir', type=Path, help='指定独立的任务目录，如旧工作树的 .local/tasks')
    commands = parser.add_subparsers(dest='action', required=True)
    listing = commands.add_parser('list', help='列出在途和待处理任务')
    listing.add_argument('--task', type=component)
    listing.add_argument('--for', dest='actor', type=nonempty, help='按委派者、执行者、接收者或接手人筛选')
    listing.add_argument('--all', action='store_true', help='包括已处理和已取消的任务')
    for action in ('plan', 'run', 'start', 'status', 'cancel', 'update', '_worker'):
        command = commands.add_parser(action, aliases=['check'] if action == 'status' else [])
        command.add_argument('task', type=component)
        if action == 'status':
            command.add_argument('batch', type=component, nargs='?')
        elif action != 'plan':
            command.add_argument('batch', type=component)
        if action in ('run', 'start'):
            command.add_argument('--goal', type=nonempty)
            command.add_argument('--by', type=nonempty)
        if action == 'start':
            command.add_argument('--executor', type=nonempty, help='登记已由宿主启动的执行者')
            route = command.add_mutually_exclusive_group()
            route.add_argument('--thread', type=nonempty, help='完成时尝试唤醒指定 Codex 会话')
            route.add_argument('--no-wake', action='store_true', help='只保存结果')
            route.add_argument('--to', type=nonempty, help='标明交付对象，供主动读取')
        if action == 'update':
            command.add_argument('--note', type=nonempty)
            change = command.add_mutually_exclusive_group()
            change.add_argument('--status', choices=('running', 'blocked', 'completed', 'failed'))
            change.add_argument('--claim', type=nonempty, help='接手人标识')
            change.add_argument('--release', type=nonempty, help='交回处理权的接手人')
            change.add_argument('--handled', type=nonempty, help='已处理的接手人，配合 --note 记录结果')
    args = parser.parse_args(argv)
    root = args.tasks_dir.resolve() if args.tasks_dir else tasks_root(TOOLS)
    if args.action == 'list':
        result = list_tasks(root, name=args.task, actor=args.actor, include_all=args.all)
    else:
        task = root/args.task
        result = dispatch(task, args)
    if args.action == '_worker':
        return 0
    print(json.dumps(result, ensure_ascii=False))
    if args.action in ('run', 'status', 'check'):
        return 0 if result['status'] == 'passed' else 1
    return 0


def dispatch(task, args):
    if args.action == 'plan':
        return overview(read_plan(task), {})
    run = task/'runs'/args.batch if args.batch else current_run(task)
    if args.action == '_worker':
        worker(task, run)
        return
    if args.action == 'start':
        thread = args.thread
        return begin(task, run, thread, background=True, by=args.by, goal=args.goal,
                     executor=args.executor, to=args.to)
    if args.action == 'run':
        return begin(task, run, None, by=args.by, goal=args.goal)
    if args.action in ('update', 'cancel'):
        return update(task, run, args)
    return summary(task, run)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError) as error:
        sys.exit(str(error))
