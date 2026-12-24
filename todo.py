"""Local personal tasks. One current record per item, independent of the caller's cwd."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile

STORE = Path(__file__).resolve().parent / '.local/todo'
BJT = timezone(timedelta(hours=8))
SERIAL = re.compile(r'[0-9]{12}[0-9a-f]{8}')


def require(ok, message):
    if not ok:
        raise ValueError(message)


def stamp(when):
    return when.astimezone(BJT).strftime('%y%m%d%H%M%S')


def bound(value):
    if re.fullmatch(r'[0-9]{12}', value):
        return datetime.strptime('20' + value, '%Y%m%d%H%M%S').replace(tzinfo=BJT)
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    return dt.astimezone(BJT) if dt.tzinfo else dt.replace(tzinfo=BJT)


def new_id(now, used):
    prefix = stamp(now)
    for _ in range(32):
        key = prefix + secrets.token_hex(4)
        if key not in used and not (STORE/'contexts'/f'{key}.md').exists():
            return key
    raise ValueError('生成待办编号冲突，请重试。')


def local(path):
    require(path.resolve() == path, '待办路径指向个人目录之外或经过链接。')
    return path


def rows():
    file = local(STORE/'todo.jsonl')
    result = {}
    if not file.exists():
        return result
    with file.open(encoding='utf-8-sig') as f:
        for number, line in enumerate(f, 1):
            try:
                item = json.loads(line)
                key = item['id']
                valid = (SERIAL.fullmatch(key) and key not in result
                         and key[:12] == stamp(bound(item['created_at']))
                         and isinstance(item['client'], str) and item['client'].strip()
                         and isinstance(item['session'], str) and item['session'].strip()
                         and isinstance(item['title'], str) and item['title'].strip()
                         and item['status'] in ('open', 'done')
                         and isinstance(item.get('when', ''), str)
                         and item.get('context', f'contexts/{key}.md') == f'contexts/{key}.md')
                require(valid, 'invalid record')
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                raise ValueError(f'todo.jsonl 第 {number} 行无效或编号重复，保留原文件。') from exc
            result[key] = item
    return result


@contextmanager
def writer():
    # Lock a stable sibling: replacing the data file changes its inode.
    local(STORE).mkdir(parents=True, exist_ok=True)
    with local(STORE/'.todo.lock').open('a+b') as handle:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield  # Closing the descriptor releases the lock on both platforms.


def atomic(path, data):
    local(path).parent.mkdir(parents=True, exist_ok=True)
    out = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    tmp = Path(out.name)
    try:
        with out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def save(items, item, note):
    data = ''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in items.values())
    if note is not None:
        path = local(STORE/item['context'])
        previous = path.read_bytes() if path.exists() else None
        atomic(path, (note.rstrip() + '\n').encode())
    try:
        atomic(STORE/'todo.jsonl', data.encode())
    except OSError:
        if note is not None:
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                atomic(path, previous)
        raise


def select(args, items, client, session):
    start, end = args.start, args.until
    require(not (start and end) or start < end, '起始时间必须早于结束时间。')
    selected = []
    for row in items.values():
        if args.here and (row['client'], row['session']) != (client, session):
            continue
        created = bound(row['created_at'])
        if (start and created < start) or (end and created >= end):
            continue
        if args.command == 'list':
            if not args.status or row['status'] == args.status:
                selected.append(row)
        elif args.target in (row['id'], row['title']):
            selected.append(row)
    if args.command != 'list':
        require(selected, '未找到指定的待办。')
        require(len(selected) == 1, '存在同名待办，请先按来源会话、时间或现场区分。')
    return selected


def write(args, client, session):
    note = sys.stdin.read() if args.note == '-' else args.note
    require(note is None or note.strip(), '现场内容不能为空。')
    with writer():
        items = rows()
        if args.command == 'add':
            now = datetime.now(BJT)
            key = new_id(now, items)
            item = dict(id=key, client=client, session=session, title=args.target.strip(),
                        created_at=now.isoformat(), status='open')
            require(item['title'], '标题不能为空。')
            items[key] = item
        else:
            item, = select(args, items, client, session)
            require(args.status or args.when is not None or note, '请指定要更新的状态、条件或现场。')
            if args.status:
                item['status'] = args.status
        if args.when is not None:
            item['when'] = args.when.strip()
        if note is not None:
            item['context'] = f"contexts/{item['id']}.md"
        save(items, item, note)
        return [item]


def check():
    records = rows()
    folder = local(STORE/'contexts')
    notes = {local(STORE/row['context']) for row in records.values() if 'context' in row}
    require(all(p.is_file() and p.stat().st_size for p in notes), '现场缺失或为空。')
    require(notes == set(folder.glob('*.md')), '存在未关联的待办现场。')
    print(f'PASS personal todos: {len(records)} records, {len(notes)} notes')


def parse():
    parser = argparse.ArgumentParser(description='个人待办。每项只有一个来源和一条当前记录。')
    commands = parser.add_subparsers(dest='command', required=True)
    for name, help_text in [('list', '列出全部或筛选待办'), ('show', '查看指定待办和现场'),
                            ('add', '新增待办'), ('update', '更新指定待办')]:
        p = commands.add_parser(name, help=help_text)
        p.add_argument('--client', help='本地客户端别名')
        p.add_argument('--session', help='本地会话别名')
        p.add_argument('--json', action='store_true', help='Agent 用的结构化输出，含内部标识')
        if name != 'list':
            p.add_argument('target', help='新增时为标题，查改时为完整标题或内部编号')
        if name != 'add':
            p.add_argument('--here', action='store_true', help='仅本会话创建的待办')
            p.add_argument('--from', dest='start', type=bound, help='创建时间下限，含。北京时间或 ISO 时间')
            p.add_argument('--until', type=bound, help='创建时间上限，不含。也支持 12 位时间前缀')
        if name in ('list', 'update'):
            p.add_argument('--status', choices=('open', 'done'))
        if name in ('add', 'update'):
            p.add_argument('--when', help='继续条件')
            p.add_argument('--note', help='完整 Markdown 现场，传 - 从标准输入读取，更新时替换原文')
    commands.add_parser('check', help='只读检查记录与现场的一致性')
    return parser.parse_args()


def main():
    args = parse()
    require((STORE.parent.parent/'instructions.md').is_file(),
            '找不到个人库，请运行个人库中 skills/todo/scripts/todo.py 的原件。')
    if args.command == 'check':
        return check()
    client, session = args.client, args.session
    if args.command == 'add' or getattr(args, 'here', False):
        require(client and client.strip() and session and session.strip(),
                '缺少可靠的会话标识，请由 Agent 传入 --client 和 --session，不猜测会话。')
    if args.command in ('add', 'update'):
        result = write(args, client, session)
    else:
        result = select(args, rows(), client, session)
    if args.command == 'show' and 'context' in result[0]:
        path = local(STORE/result[0]['context'])
        require(path.is_file(), '待办现场缺失，请先核对个人库备份。')
        result[0]['note'] = path.read_text(encoding='utf-8-sig')
    if args.json:
        print(json.dumps({'current_client': client, 'items': result}, ensure_ascii=False))
        return
    print('当前客户端 ·', client or '全部')
    if not result:
        print('没有符合条件的待办。')
    for item in result:
        when = f" · {item['when']}" if item.get('when') else ''
        mark = 'x' if item['status'] == 'done' else ' '
        created = bound(item['created_at']).strftime('%Y-%m-%d %H:%M:%S')
        print(f"- [{mark}] {item['title']} · {created} · {item['client']}{when}")
        if 'note' in item:
            print(item['note'])


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError) as exc:
        sys.exit(f'待办操作失败。{exc}')
