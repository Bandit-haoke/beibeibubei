# -*- coding: utf-8 -*-
"""核对成段润色有没有加字/改坏内容：对比「配对原文」与「润色后正文」。"""
import re
import sys

import pymysql

import pathlib as _pl  # noqa: E402
ROOT = _pl.Path(__file__).resolve().parents[1]  # 本脚本位于 <root>/scripts/
ENV = ROOT / 'beibei-agent' / '.env'

env = {}
for line in open(str(ENV), encoding='utf-8'):
    m = re.match(r'\s*([A-Z_]+)\s*=\s*(.*)', line)
    if m:
        env[m.group(1)] = m.group(2).strip().strip('"').strip("'")

conn = pymysql.connect(host=env['MYSQL_HOST'], port=int(env['MYSQL_PORT']),
                       user=env['MYSQL_USER'], password=env['MYSQL_PASSWORD'],
                       database=env['MYSQL_DB'], charset='utf8mb4')
cur = conn.cursor()
cur.execute('SELECT content FROM bb_interview_note WHERE id=3')
content = cur.fetchone()[0]

print('===== 「这个」的上下文（判断是填充词还是正常指代）=====')
for m in list(re.finditer('这个', content))[:14]:
    s, e = max(0, m.start() - 12), min(len(content), m.end() + 14)
    print('  ...%s...' % content[s:e].replace('\n', ' '))

print()
print('===== 「就是」的上下文 =====')
for m in list(re.finditer('就是', content))[:12]:
    s, e = max(0, m.start() - 12), min(len(content), m.end() + 14)
    print('  ...%s...' % content[s:e].replace('\n', ' '))

print()
print('===== 疑似被加字处 =====')
for kw in ['加 Java', 'Python 测', '微服务测', '这个加']:
    for m in re.finditer(re.escape(kw), content):
        s, e = max(0, m.start() - 45), min(len(content), m.end() + 45)
        print('  [%s] ...%s...' % (kw, content[s:e].replace('\n', ' ')))

# 用原始转写核对：润色后出现但原文完全没有的实词
cur.execute('SELECT group_concat(raw_text SEPARATOR "") FROM bb_interview_note_turn WHERE note_id=3')
raw = cur.fetchone()[0] or ''
print()
print('===== 润色后出现、但原始转写里没有的 2 字以上中文串（可能是模型加的）=====')
polished_cjk = set()
for m in re.finditer(r'[\u4e00-\u9fff]{2,}', content):
    polished_cjk.add(m.group(0))
suspect = []
for term in polished_cjk:
    if term not in raw and len(term) >= 2:
        suspect.append(term)
suspect.sort(key=len, reverse=True)
for t in suspect[:25]:
    print('  %s' % t)
print('  （共 %d 个，多数应是模型把"这个加 Java"这类空格重排后的产物）' % len(suspect))
conn.close()
