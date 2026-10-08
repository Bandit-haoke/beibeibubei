# -*- coding: utf-8 -*-
"""校验 docs/sql/interview_note.sql 里的提示词 INSERT 语句：语法 + 转义。

做法：在事务里真的执行一遍，看能否插入 5 条、内容长度是否合理，然后**回滚**，
数据库不会被改动。这样能真正验证转义（单引号、反斜杠、换行）是对的。
"""
import re
import sys

import pymysql

import pathlib as _pl  # noqa: E402
ROOT = _pl.Path(__file__).resolve().parents[1]  # 本脚本位于 <root>/scripts/
ENV = ROOT / 'beibei-agent' / '.env'
DOC = ROOT / 'docs' / 'sql' / 'interview_note.sql'

env = {}
for line in open(str(ENV), encoding='utf-8'):
    m = re.match(r'\s*([A-Z_]+)\s*=\s*(.*)', line)
    if m:
        env[m.group(1)] = m.group(2).strip().strip('"').strip("'")

sql = open(str(DOC), encoding='utf-8').read()
marker = 'INSERT INTO ' + chr(96) + 'bb_prompt_template' + chr(96)
idx = sql.find(marker)
if idx < 0:
    print('🔴 找不到 INSERT 语句')
    sys.exit(1)

# 找第一条完整语句。
#
# ⚠️ 两处坑（都踩了）：
#   1. 括号配平必须从 VALUES 之后开始 —— 第一个 ( 是列名列表的括号；
#   2. VALUES 后面是**多个并列的 (...) 组**（每条提示词一组），
#      所以第一次 depth 归零只是第一条记录的结尾，不是语句结尾。
#      正确判据：depth 归零后，下一个非空白字符是不是 ';'。
seg = sql[idx:]
values_at = seg.upper().find('VALUES')
scan_from = seg.find('(', values_at) if values_at >= 0 else seg.find('(')
depth = 0
end = -1
for k in range(scan_from, len(seg)):
    ch = seg[k]
    if ch == '(':
        depth += 1
    elif ch == ')':
        depth -= 1
        if depth == 0:
            rest = seg[k + 1:].lstrip()
            if rest.startswith(';'):
                end = k + 1
                break
if end < 0:
    print('🔴 没找到语句结尾，SQL 可能被改坏')
    sys.exit(1)
stmt = seg[:end] + ';'
print('语句长度: %d 字符，包含 %d 条提示词'
      % (len(stmt), stmt.count('INTERVIEW_NOTE_')))

conn = pymysql.connect(host=env['MYSQL_HOST'], port=int(env['MYSQL_PORT']),
                       user=env['MYSQL_USER'], password=env['MYSQL_PASSWORD'],
                       database=env['MYSQL_DB'], charset='utf8mb4')
cur = conn.cursor()
try:
    conn.begin()
    cur.execute("DELETE FROM bb_prompt_template WHERE code LIKE 'INTERVIEW_NOTE%%'")
    cur.execute(stmt)
    print('✅ 语句执行成功，插入 %d 行（即将回滚）' % cur.rowcount)
    cur.execute("SELECT code, name, LENGTH(content), version, "
                "JSON_LENGTH(variables) FROM bb_prompt_template "
                "WHERE code LIKE 'INTERVIEW_NOTE%%' ORDER BY code")
    print()
    print('  %-28s %-20s %6s %4s %4s' % ('code', 'name', '长度', '版本', '变量'))
    for r in cur.fetchall():
        print('  %-28s %-20s %6s %4s %4s' % r)
    # 抽查新提示词的换行是否正确还原
    cur.execute("SELECT content FROM bb_prompt_template WHERE code='INTERVIEW_NOTE_QA_POLISH'")
    content = cur.fetchone()[0]
    print()
    print('  QA_POLISH 换行数: %d（应为多行，说明 \\n 转义正确）' % content.count('\n'))
    print('  含 %s 占位符: %s' % ('{items}', '{items}' in content))
    print('  含改写示例: %s' % ('【示例】' in content))
    conn.rollback()
    print()
    print('已回滚，数据库未改动')
except Exception as exc:
    conn.rollback()
    print('🔴 执行失败:', exc)
    sys.exit(1)
finally:
    conn.close()
