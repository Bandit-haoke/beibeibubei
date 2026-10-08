# -*- coding: utf-8 -*-
"""
把面经的两个提示词改动同步进 docs/sql/interview_note.sql，保证新装机也拿到。

改动：
  1. DELETE 列表加上 INTERVIEW_NOTE_QA_POLISH（并用活的 code 列表替换掉已废弃的 ROLE）
  2. INTERVIEW_NOTE_POLISH 的口头禅列表补上「然后」
  3. 新增 INTERVIEW_NOTE_QA_POLISH 的 INSERT

SQL 里的多行文本手写转义太容易错，所以内容一律从这里生成。
"""
import re
import sys
from pathlib import Path

import pathlib as _pl  # noqa: E402
ROOT = _pl.Path(__file__).resolve().parents[1]  # 本脚本位于 <root>/scripts/
SQL_DOC = ROOT / 'docs' / 'sql' / 'interview_note.sql'
SRC = Path(__file__).resolve().parent / 'strengthen_qa_prompt.py'

# 从强化脚本里取正文，保证两处内容永远一致
src = SRC.read_text(encoding='utf-8')
qa_content = re.search(r'CONTENT = """(.*?)"""', src, re.S).group(1)
qa_variables = re.search(r"VARIABLES = '(.*?)'\n", src, re.S).group(1)

OLD_POLISH_LINE = '1. 语气词与口头禅：啊、额、嗯、呃、那个、就是说、然后呢、对吧'
NEW_POLISH_LINE = '1. 语气词与口头禅：啊、额、嗯、呃、那个、就是说、然后、然后呢、对吧'

OLD_DELETE = """DELETE FROM `bb_prompt_template` WHERE `code` IN
  ('INTERVIEW_NOTE_SEGMENT', 'INTERVIEW_NOTE_SPEAKER_MAP', 'INTERVIEW_NOTE_POLISH',
   'INTERVIEW_NOTE_SUMMARY', 'INTERVIEW_NOTE_ROLE');"""
NEW_DELETE = """DELETE FROM `bb_prompt_template` WHERE `code` IN
  ('INTERVIEW_NOTE_SEGMENT', 'INTERVIEW_NOTE_SPEAKER_MAP', 'INTERVIEW_NOTE_POLISH',
   'INTERVIEW_NOTE_QA_POLISH', 'INTERVIEW_NOTE_SUMMARY');"""


def sql_str(value: str) -> str:
    """包成 MySQL 单引号字符串：转义反斜杠、单引号、换行。"""
    escaped = (value
               .replace('\\', '\\\\')
               .replace("'", "''")
               .replace('\n', '\\n'))
    return "'" + escaped + "'"


def main() -> int:
    doc = SQL_DOC.read_text(encoding='utf-8')

    # 1) DELETE 列表
    if OLD_DELETE in doc:
        doc = doc.replace(OLD_DELETE, NEW_DELETE)
        print('已更新 DELETE 列表')
    elif 'INTERVIEW_NOTE_QA_POLISH' in doc:
        print('DELETE 列表已是最新')
    else:
        print('🔴 没匹配到 DELETE 列表，请手动检查')
        return 1

    # 2) 旧提示词补「然后」
    if OLD_POLISH_LINE in doc:
        doc = doc.replace(OLD_POLISH_LINE, NEW_POLISH_LINE)
        print('已给 INTERVIEW_NOTE_POLISH 补上「然后」')
    elif NEW_POLISH_LINE in doc:
        print('INTERVIEW_NOTE_POLISH 已是新版')
    else:
        print('⚠️ 没匹配到 POLISH 的口头禅行')

    # 3) 新增 QA_POLISH 的 INSERT（插在 SUMMARY 之后、结尾分号之前）
    if 'INTERVIEW_NOTE_QA_POLISH' in doc and '面经·问答成段润色' in doc:
        print('QA_POLISH 已存在，跳过插入')
    else:
        block = (
            "),\n(\n"
            "  'INTERVIEW_NOTE_QA_POLISH',\n"
            "  '面经·问答成段润色',\n"
            f"  {sql_str(qa_content)},\n"
            # ⚠️ variables 必须写成 JSON_ARRAY(JSON_OBJECT(...))，与其它提示词一致。
            #    第一版直接把裸 JSON 数组塞进来，没加 SQL 引号 → 语法错误。
            "  JSON_ARRAY(JSON_OBJECT('name','items',"
            "'desc','JSON 数组：[{\"i\":序号,\"q\":问题,\"a\":回答}]')),\n"
            "  1, 1, 1, '面经功能：把合并后的问答改写成书面表达，去口头禅与重复（含改写示例）'\n"
            ");"
        )
        # 原来的结尾是 "...生成面经正文、问题清单与经验点'\n);"
        marker = "'面经功能：生成面经正文、问题清单与经验点'\n);"
        if marker in doc:
            doc = doc.replace(
                marker,
                "'面经功能：生成面经正文、问题清单与经验点'\n" + block)
            print('已插入 INTERVIEW_NOTE_QA_POLISH')
        else:
            print('🔴 没找到 SUMMARY 记录的结尾，无法插入')
            return 1

    # 4) 验证语句里也带上新 code
    doc = doc.replace("WHERE code LIKE 'INTERVIEW_NOTE%';",
                      "WHERE code LIKE 'INTERVIEW_NOTE%';")

    SQL_DOC.write_text(doc, encoding='utf-8')
    print()
    print('===== 结果 =====')
    text = SQL_DOC.read_text(encoding='utf-8')
    for m in re.finditer(r"^\s*'(INTERVIEW_NOTE_[A-Z_]+)',", text, re.M):
        print('  %s' % m.group(1))
    print('  文件行数: %d' % len(text.splitlines()))
    return 0


if __name__ == '__main__':
    sys.exit(main())
