#!/usr/bin/env python3
"""Check BOLT output, not the optimizer's estimate of its layout.

compare_elf.py BASE OTHER [--log COLOR_LOG] [--out REPORT.json]
Without a log, require identical code. A log must contain exactly one known
coloring decision. Only a committed optimization may change the code. Compare
SHF_EXECINSTR sections and address-ordered defined function symbols, not the
whole file: e.g. .note.bolt_info records the (different) optimizer argv.
"""

import argparse
import hashlib
import json
import mmap
import re
import struct
from pathlib import Path


# Linux x86-64, little endian ELF64. Use mmap rather than loading Clang into
# Python memory or collecting hundreds of thousands of lines of readelf output.
SECTION = struct.Struct('<IIQQQQIIQQ')
SYMBOL = struct.Struct('<IBBHQQ')
HOT_START, HOT_END = b'__hot_start', b'__hot_end'


def sha256(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def _inspect(data):
    if data[:6] != b'\x7fELF\x02\x01' or data[18:20] != b'\x3e\0':
        raise ValueError('expected a little-endian x86-64 ELF file')
    table, = struct.unpack_from('<Q', data, 40)
    stride, count, names = struct.unpack_from('<HHH', data, 58)
    if not table or stride != SECTION.size or not 0 < names < count:
        raise ValueError('missing or unsupported ELF section table')
    headers = [SECTION.unpack_from(data, table + i * stride) for i in range(count)]

    def string(index, pos):
        _, kind, _, _, offset, size, *_ = headers[index]
        end = data.find(b'\0', offset + pos, offset + size)
        if kind != 3 or end < 0 or offset + size > len(data):
            raise ValueError('invalid ELF string table')
        return data[offset + pos:end]

    sections = [string(names, h[0]) for h in headers]
    code, funcs, hot = [], [], {}
    static_functions = 0
    for section, h in zip(sections, headers):
        _, kind, flags, addr, offset, size, link, _, _, entsize = h
        if flags & 4:  # SHF_EXECINSTR
            if kind == 8 or offset + size > len(data):  # SHT_NOBITS or truncated
                raise ValueError(f'no machine code for {section!r}')
            digest = hashlib.sha256(memoryview(data)[offset:offset + size]).hexdigest()
            code.append(dict(name=section.decode(errors='surrogateescape'), address=addr,
                             size=size, flags=flags, type=kind, sha256=digest))
        if kind not in (2, 11):  # SHT_SYMTAB, SHT_DYNSYM
            continue
        if entsize != SYMBOL.size or size % entsize or offset + size > len(data):
            raise ValueError('invalid symbol table')
        for pos in range(offset, offset + size, entsize):
            name, info, other, shndx, value, length = SYMBOL.unpack_from(data, pos)
            if not shndx:  # imported symbols have no function body in this ELF
                continue
            label = string(link, name)
            if label in (HOT_START, HOT_END):
                hot[label] = value
            if info & 15 in (2, 10):  # STT_FUNC, STT_GNU_IFUNC
                owner = sections[shndx] if shndx < count else str(shndx).encode()
                funcs.append((value, label, length, owner, info, other, section))
                static_functions += kind == 2
    if not sum(s['size'] for s in code) or not static_functions:
        raise ValueError('need executable sections and an unstripped function symbol table')
    code.sort(key=lambda s: (s['address'], s['name']))
    # Canonicalize aliases at a single address. Retain symbol multiplicity,
    # exact (untruncated) names, section, binding, visibility, address and size.
    funcs.sort()
    symbols, order = hashlib.sha256(), hashlib.sha256()
    for value, label, length, owner, info, other, section in funcs:
        order.update(label + b'\0')
        symbols.update(struct.pack('<QQBB', value, length, info, other))
        symbols.update(b'\0'.join((label, owner, section, b'')))
    return dict(binary_bytes=len(data), binary_sha256=hashlib.sha256(data).hexdigest(),
                exec_sections=code, exec_bytes=sum(s['size'] for s in code),
                function_symbols=len(funcs), functions_sha256=symbols.hexdigest(),
                order_sha256=order.hexdigest(), hot_start=hot.get(HOT_START),
                hot_end=hot.get(HOT_END))


def inspect_elf(path):
    with Path(path).open('rb') as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
        result = _inspect(data)
    result['path'] = str(path)
    start, end = result['hot_start'], result['hot_end']
    result['hot_bytes'] = end - start if None not in (start, end) else None
    return result


def decision(log):
    if log is None:
        return 'identical-required', ''
    lines = re.findall(r'^BOLT-INFO: cache-set coloring: (.+)$',
                       Path(log).read_text(errors='replace'), re.MULTILINE)
    if len(lines) == 1:
        for prefix, gate in [('skipped', 'skipped'),
                             ('no profitable change committed', 'no-change'),
                             ('analyzed ', 'committed')]:
            if lines[0].startswith(prefix):
                return gate, lines[0]
    raise ValueError(f'{log}: missing, ambiguous or unknown coloring decision: {lines}')


def compare(base, candidate, log=None):
    gate, summary = decision(log)
    unchanged = gate != 'committed'
    same_code = base['exec_sections'] == candidate['exec_sections']
    same_funcs = base['functions_sha256'] == candidate['functions_sha256']
    same_order = base['order_sha256'] == candidate['order_sha256']
    same_hot = all(base[k] == candidate[k] for k in ('hot_start', 'hot_end'))
    row = dict(gate=gate, require_identical=unchanged, exec_equal=same_code,
               functions_equal=same_funcs, order_equal=same_order, hot_equal=same_hot,
               passed=not unchanged or (same_code and same_funcs and same_order and same_hot),
               coloring_summary=summary, baseline=base, candidate=candidate)
    for field in ('hot', 'exec', 'binary'):
        key = field + '_bytes'
        before, after = base[key], candidate[key]
        row['base_' + key], row[key] = before, after
        if None not in (before, after):
            row[field + '_delta_bytes'] = after - before
            row[field + '_delta_pct'] = 100 * (after - before) / before if before else None
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('baseline', type=Path)
    parser.add_argument('candidate', type=Path)
    parser.add_argument('--log', type=Path)
    parser.add_argument('--out', type=Path, help='create a new JSON evidence file')
    args = parser.parse_args()
    result = compare(inspect_elf(args.baseline), inspect_elf(args.candidate), args.log)
    report = json.dumps(result, indent=2) + '\n'
    if args.out:
        with args.out.open('x') as f:
            f.write(report)
    print(report, end='')
    if not result['passed']:
        raise SystemExit('ELF equality assertion failed')


if __name__ == '__main__':
    main()
