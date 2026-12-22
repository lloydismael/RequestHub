"""Replace duplicated runtime pins in pip-compile output with a hashed lock include."""

import re
from pathlib import Path

INCLUDE = '-r requirements-lock.txt'


def blocks(text):
    result = {}
    for block in re.split(r'\n(?=\S)', text.strip()):
        if block.startswith('#') or block == INCLUDE:
            continue
        match = re.match(r'([\w.-]+)==', block)
        if not match or '    --hash=sha256:' not in block:
            raise ValueError(f'Unexpected lock entry: {block.splitlines()[0]}')
        name = re.sub(r'[-_.]+', '-', match[1].lower())
        if name in result:
            raise ValueError(f'Duplicate pin: {name}')
        result[name] = block
    return result


def split_capture(runtime, capture):
    shared = blocks(runtime)
    resolved = blocks(capture)
    for name, block in shared.items():
        if name not in resolved or resolved[name].split('\n    #')[0] != block.split('\n    #')[0]:
            raise ValueError(f'Missing or mismatched runtime pin or hashes: {name}')
    extras = [block for name, block in resolved.items() if name not in shared]
    return '\n'.join(['# Generated from pip-compile output by scripts/split_capture_lock.py', INCLUDE, *extras, ''])


if __name__ == '__main__':
    path = Path('requirements-changelog-capture.txt')
    output = split_capture(Path('requirements-lock.txt').read_text(encoding='utf-8'), path.read_text(encoding='utf-8'))
    path.write_text(output, encoding='utf-8', newline='\n')
