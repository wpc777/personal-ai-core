"""用已确认的 JSON 样例导出 Mock 或核对实际报文。"""
import argparse
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import sys


JSON_TYPES = {
    dict: 'object', list: 'array', str: 'string', bool: 'boolean',
    int: 'number', Decimal: 'number', type(None): 'null',
}


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'重复字段 {key!r}')
        result[key] = value
    return result


def reject_constant(token):
    raise ValueError(f'非法 JSON 数字 {token}')


def decode(text):
    # 按十进制比较，避免精度损失让不同金额或大数通过。
    return json.loads(text, parse_float=Decimal, parse_constant=reject_constant,
                      object_pairs_hook=unique_object)


def read_sample(filename, side):
    try:
        raw = sys.stdin.buffer.read() if filename == '-' else Path(filename).read_bytes()
        return raw, decode(raw.decode('utf-8-sig'))
    except (OSError, ValueError, InvalidOperation, RecursionError) as error:
        raise ValueError(f'{side} {filename} {error}') from error


def field_path(path, key):
    if key.isidentifier():
        return f'{path}.{key}'
    return f'{path}[{json.dumps(key, ensure_ascii=False)}]'


def children(path, node):
    if isinstance(node, list):
        return {f'{path}[{i}]': value for i, value in enumerate(node)}
    if isinstance(node, dict):
        return {field_path(path, key): value for key, value in node.items()}
    return {}


def prepare(expected, json_strings, ignored):
    # 只用样例校验选项。实际报文缺少父节点时，仍应报告漏字段。
    unmatched = json_strings | ignored
    decoded = {}

    def visit(path, value):
        unmatched.discard(path)
        if path in json_strings:
            if not isinstance(value, str):
                raise ValueError(f'expected {path} 需要 JSON 字符串')
            try:
                value = decode(value)
            except (ValueError, InvalidOperation, RecursionError) as error:
                raise ValueError(f'expected {path} {error}') from error
            decoded[path] = value
        if path in ignored and isinstance(value, (dict, list)):
            raise ValueError(f'--ignore-value {path} 只能指定标量')
        if unmatched:
            for child, item in children(path, value).items():
                visit(child, item)

    visit('$', expected)
    if unmatched:
        raise ValueError('样例中找不到路径 ' + ', '.join(sorted(unmatched)))
    return decoded


def compare(expected, actual, decoded, ignored, structure_only):
    diffs = []

    def visit(path, left, right):
        # 外层仍须为字符串，直接传内层对象也要报告类型错误。
        if path in decoded and isinstance(right, str):
            left = decoded[path]
            try:
                right = decode(right)
            except (ValueError, InvalidOperation, RecursionError) as error:
                diffs.append(dict(path=path, kind='invalid_json', error=str(error)))
                return

        expected_type = JSON_TYPES[type(left)]
        actual_type = JSON_TYPES[type(right)]
        if expected_type != actual_type:
            diffs.append(dict(path=path, kind='type', expected=expected_type, actual=actual_type))
        elif isinstance(left, (dict, list)):
            remaining = children(path, right)
            for child, value in children(path, left).items():
                if child in remaining:
                    visit(child, value, remaining.pop(child))
                else:
                    diffs.append(dict(path=child, kind='missing'))
            for child in remaining:
                diffs.append(dict(path=child, kind='extra'))
        elif not structure_only and path not in ignored and left != right:
            diffs.append(dict(path=path, kind='value', expected=left, actual=right))

    visit('$', expected, actual)
    return diffs


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def arguments(argv):
    parser = Parser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    check = commands.add_parser('check', allow_abbrev=False, help='核对实际报文')
    mock = commands.add_parser('mock', allow_abbrev=False, help='向标准输出原样导出样例')
    for command in (check, mock):
        command.add_argument('expected', metavar='EXPECTED', help='样例文件，- 表示标准输入')
        command.add_argument('--json-string', action='append', default=[], metavar='PATH',
                             help='解析指定路径的 JSON 字符串，可重复')
    mock.set_defaults(ignore_value=[])
    check.add_argument('actual', metavar='ACTUAL', help='实际报文文件，- 表示标准输入')
    check.add_argument('--structure-only', action='store_true', help='只核对结构和类型')
    check.add_argument('--ignore-value', action='append', default=[], metavar='PATH',
                       help='跳过指定标量的值比对，仍核对类型，可重复')
    args = parser.parse_args(argv)
    if args.action == 'check' and args.expected == args.actual == '-':
        raise ValueError('仅一个输入可使用 -')
    return args


def main(argv=None):
    try:
        args = arguments(argv)
        raw, expected = read_sample(args.expected, 'expected')
        ignored = set(args.ignore_value)
        decoded = prepare(expected, set(args.json_string), ignored)
        if args.action == 'mock':
            sys.stdout.buffer.write(raw)
            return 0
        _, actual = read_sample(args.actual, 'actual')
        diffs = compare(expected, actual, decoded, ignored, args.structure_only)
        result = dict(ok=not diffs, diffs=diffs)
        code = 1 if diffs else 0
    except (ValueError, RecursionError) as error:
        result = dict(ok=False, error=str(error))
        code = 2
    line = json.dumps(result, ensure_ascii=False, separators=(',', ':'), default=str)
    sys.stdout.buffer.write((line + '\n').encode('utf-8', 'backslashreplace'))
    return code


if __name__ == '__main__':
    sys.exit(main())
