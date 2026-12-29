"""
背备不悲 · 岗位类型与简历文本小工具

模拟面试不能默认所有岗位都是「Java 后端」：
  - 用户填「人力资源」时，面试官就不该再问 Java / Spring / 八股题；
  - 简历解析没有识别出姓名时，用规则从原文兜底；
  - 粘贴简历时用户手填的意向岗位，不能被模型输出覆盖。

真实模型与 Mock 模型共用这里的判定，保证两条链路行为一致。
"""

from __future__ import annotations

import re

# 缺省岗位。刻意不再写死「Java 后端开发工程师」——
# 那会让非技术岗位（如人力资源）也被带进 Java 技术面试。
DEFAULT_JOB_TITLE = "通用岗位"

# 先判非技术岗：「产品经理（AI 方向）」应该按非技术岗处理
_NON_TECH_HINTS = (
    "人力资源", "人力", "hr", "招聘", "人事", "行政", "文员", "助理",
    "产品经理", "产品助理", "产品专员", "产品运营",
    "运营", "市场", "营销", "品牌", "公关", "新媒体", "文案", "编辑", "记者",
    "销售", "商务", "客户经理", "客户成功", "客服", "渠道",
    "财务", "会计", "出纳", "审计", "税务", "风控", "合规", "法务", "律师",
    "教师", "老师", "讲师", "教研", "培训", "教育", "辅导员",
    "设计", "美工", "视觉", "交互", "用户体验", "ux", "ui",
    "咨询", "顾问", "管培", "管理培训生", "采购", "供应链", "物流", "仓储",
    "店长", "督导", "翻译", "外贸", "单证", "秘书", "前台",
)

_TECH_HINTS = (
    "开发", "工程师", "程序", "程序员", "算法", "架构", "后端", "前端", "全栈",
    "测试", "运维", "sre", "devops", "dba", "嵌入式", "客户端", "移动端",
    "java", "python", "golang", "go", "c++", "c#", "php", "javascript", "node",
    "ios", "android", "鸿蒙", "harmony", "大数据", "人工智能", "机器学习", "深度学习",
    "计算机", "软件", "信息技术", "网络安全", "信息安全", "技术支持", "实施工程师",
    "数据分析", "数据开发", "数据仓库", "数仓", "ai", "云计算", "物联网",
)


def classify_job(job_title: str | None) -> str:
    """返回 tech / non_tech / general。"""
    title = (job_title or "").strip().lower()
    if not title:
        return "general"
    if any(k in title for k in _NON_TECH_HINTS):
        return "non_tech"
    if any(k in title for k in _TECH_HINTS):
        return "tech"
    return "general"


def is_non_tech(job_title: str | None) -> bool:
    return classify_job(job_title) == "non_tech"


def job_prompt_note(job_title: str | None, purpose: str = "ask") -> str:
    """
    给 Prompt 追加的岗位约束。tech 岗返回空串（保持原有技术面试模板行为）。

    purpose: parse / ask / eval / report
    """
    title = (job_title or "").strip()
    kind = classify_job(title)
    if kind == "tech" or not title:
        return ""

    if kind == "non_tech":
        if purpose == "parse":
            return (
                f"\n【岗位类型约束（优先级最高）】\n"
                f"候选人的意向岗位是「{title}」，属于非技术岗位。\n"
                f"- skills 抽该岗位真正需要的能力与工具（如招聘、绩效管理、劳动法、Excel），"
                f"**不要**把简历里出现的 Java、Spring、MySQL 等编程技术词当成技能；\n"
                f"- projects / workExperience / highlights 优先抽取与该岗位相关的经历；\n"
                f"- targetPosition 填「{title}」。\n"
            )
        if purpose == "eval":
            return (
                f"\n【岗位类型约束（优先级最高）】\n"
                f"本次面试的目标岗位是「{title}」（非技术岗位）。\n"
                f"- 维度 techAccuracy 在本场按「岗位专业能力准确性」理解，评价其回答是否体现该岗位的专业素养；\n"
                f"- 不要因为回答里没有编程、算法、数据库等技术内容而扣分；\n"
                f"- relevance 评估回答与「{title}」岗位要求的匹配程度。\n"
            )
        if purpose == "report":
            return (
                f"\n【岗位类型约束（优先级最高）】\n"
                f"本次面试的目标岗位是「{title}」（非技术岗位）。\n"
                f"- 评估维度与 weakPoints 围绕该岗位的专业能力（如沟通、招聘、培训、员工关系、业务理解），"
                f"不要出现编程技术栈相关的薄弱项；\n"
                f"- knowledgePoints 用该岗位的专业术语（如「结构化面试」「绩效面谈」「劳动法」），"
                f"不要写 Java、Spring、MySQL 等编程名词。\n"
            )
        # ask
        return (
            f"\n【岗位类型约束（优先级最高）】\n"
            f"本次面试的目标岗位是「{title}」，属于非技术岗位，不是研发/编程岗位。\n"
            f"- 简历里出现的 Java、Spring、MySQL 等编程技术栈与本次面试无关："
            f"**禁止**围绕编程语言、框架、算法、数据库、八股文、技术原理出题；\n"
            f"- 所有问题必须围绕「{title}」岗位的核心专业能力、行为面、情景题以及简历中的相关经历；\n"
            f"- type 只能使用 INTRO / BEHAVIOR / SCENARIO / PROJECT / FOLLOWUP，禁止使用 TECH；\n"
            f"- 不要因为候选人回答里没有技术内容就认为答得不好。\n"
        )

    # general：不确定是不是技术岗时，按岗位本身出题，不要默认成 Java 后端
    if purpose == "parse":
        return (
            f"\n【岗位类型约束】候选人的意向岗位是「{title}」，"
            f"skills 只抽与该岗位相关的真实能力，不要默认成编程技术栈。\n"
        )
    return (
        f"\n【岗位类型约束】本次面试的目标岗位是「{title}」，"
        f"请严格围绕这个岗位的要求出题与评分，不要默认成 Java 后端或编程技术面试；"
        f"与岗位无关的编程技术名词不要主动引入。\n"
    )


# ---------------------------------------------------------------------------
#  简历原文兜底识别
# ---------------------------------------------------------------------------

# 简历里常见的标题/栏目名，绝不是候选人姓名
_NAME_BLOCKLIST = {
    "个人简历", "求职简历", "应聘简历", "简历", "基本信息", "个人信息", "个人资料",
    "教育背景", "教育经历", "工作经历", "实习经历", "项目经历", "项目经验",
    "专业技能", "技能特长", "技能清单", "技术栈", "自我评价", "个人评价", "个人优势",
    "联系方式", "求职意向", "求职目标", "联系电话", "手机号码", "电子邮箱", "邮箱",
    "姓名", "性别", "年龄", "学历", "专业", "现居地", "所在城市", "简介", "概述",
    "荣誉奖项", "获奖情况", "校园经历", "实践经历", "证书", "语言能力", "培训经历",
    "工作内容", "主要职责", "个人总结", "兴趣爱好", "资格证书", "期望薪资", "到岗时间",
}

_CJK_NAME = re.compile(r"^[\u4e00-\u9fff·]{2,6}$")


def _looks_like_name(text: str) -> bool:
    text = text.strip()
    if not text or text in _NAME_BLOCKLIST:
        return False
    if not _CJK_NAME.match(text):
        return False
    # 2~4 字最常见；5~6 字只接受带间隔号的少数民族姓名
    if len(text) > 4 and "·" not in text:
        return False
    return True


def guess_name_from_text(raw_text: str) -> str:
    """LLM/Mock 没抽出姓名时，从简历原文里用规则兜底。"""
    text = raw_text or ""
    # 1) 显式「姓名：张三」
    m = re.search(r"姓\s*名\s*[:：]\s*([\u4e00-\u9fff·]{2,6})", text)
    if m and _looks_like_name(m.group(1)):
        return m.group(1)

    # 2) 前 8 行里找第一段像姓名的文本（常见格式：张三 | 男 | 22岁 / 张三 138xxxx）
    for line in text.splitlines()[:8]:
        line = line.strip()
        if not line:
            continue
        for token in re.split(r"[\s|｜·•/,，;；\t]+", line):
            token = token.strip("：:（）()[]【】")
            if _looks_like_name(token):
                return token
    return ""


def extract_target_position(raw_text: str) -> str:
    """从简历原文里找「求职意向 / 应聘岗位 / 意向岗位」。"""
    m = re.search(
        r"(?:求职意向|应聘岗位|意向岗位|目标岗位|求职目标|应聘职位|期望职位)\s*[:：]\s*([^\s|｜,，;；/（(]{2,30})",
        raw_text or "",
    )
    if m:
        return m.group(1).strip()
    return ""


def extract_skill_section(raw_text: str) -> list[str]:
    """从简历的「专业技能 / 技能」栏目里按分隔符拆出技能词（Mock 模式用）。"""
    lines = [ln.strip() for ln in (raw_text or "").splitlines()]
    collecting = False
    collected: list[str] = []
    heading = re.compile(r"^(?:专业技能|技能特长|技能清单|核心技能|个人技能|技能|核心能力|专业能力)\s*[:：]?")
    other_heading = re.compile(
        r"^(?:教育背景|教育经历|工作经历|实习经历|项目经历|项目经验|自我评价|个人评价|"
        r"荣誉奖项|获奖情况|校园经历|实践经历|证书|工作内容|主要职责|基本信息)"
    )
    for line in lines:
        if heading.match(line):
            collecting = True
            rest = heading.sub("", line).strip(" :：")
            if rest:
                collected.append(rest)
            continue
        if collecting:
            if other_heading.match(line):
                break
            if line:
                collected.append(line)
    out: list[str] = []
    seen: set[str] = set()
    for chunk in collected:
        for item in re.split(r"[、,，/|｜;；。\n]+", chunk):
            item = re.sub(r"^[-*·•\d.\s]+", "", item).strip(" ：:")
            if not (2 <= len(item) <= 24):
                continue
            key = item.lower().replace(" ", "")
            if key in seen:
                continue
            seen.add(key)
            out.append(item)
    return out[:20]
