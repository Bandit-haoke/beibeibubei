-- ============================================================================
--  背备不悲 · 模拟面试 Prompt 模板 v3
--
--  修的问题：
--    1. 非技术岗位（如人力资源）仍被当成 Java 技术面试：ASK/EVAL/REPORT 补齐岗位适配规则；
--    2. 面试官重复问同一道题：明确「换问法也算重复」，并要求参考上一轮点评；
--    3. 回答评分失真：EVAL 给出五维评分锚点，并声明示例里的 0 只是占位；
--    4. 简历姓名识别不出来：RESUME_PARSE 明确先抽姓名，并加入意向岗位变量。
--
--  执行方式：python scripts/apply_sql.py docs/sql/interview_prompt_v3.sql
--  （需先执行过 interview.sql 与 interview_prompt_v2.sql）
--  幂等：重复执行不会生成 v4（WHERE 里卡了 version = 2）
-- ============================================================================

SET NAMES utf8mb4;
USE `beibei`;

-- ----------------------------------------------------------------------------
--  RESUME_PARSE v3
-- ----------------------------------------------------------------------------
INSERT INTO `bb_prompt_template`
  (`code`, `name`, `content`, `variables`, `version`, `is_active`, `builtin`, `remark`)
SELECT 'RESUME_PARSE', '简历结构化抽取',
'你是资深 HR 兼面试官。下面是一份候选人简历的原文，请抽取结构化档案。
【简历原文】
{resume_text}
【意向岗位】{target_position}
要求：
1. 只抽取原文真实出现的信息，不要脑补；没有的字段留空；
2. name 填候选人真实姓名（通常位于简历开头）；原文确实没有姓名才留空；
3. 在校生/应届生且无正式工作经历时 years 填 0，不要从项目经历推测工作年限；
4. skills 抽原子能力/工具名词，同一项只出现一次，最多 20 个，按意向岗位相关度优先；如果意向岗位不是技术岗，不要把编程技术词当技能；
5. projects 每条都要带 evidence（简历原文原话），后面要靠它追问核实；
6. risks 填可疑或模糊的点（时间线断档、只有名词没有成果），供重点追问。
严格只输出 JSON：{"name":"","years":0,"education":"","school":"","major":"","currentCompany":"","currentTitle":"","targetPosition":"","skills":[],"projects":[{"name":"","role":"","period":"","techStack":[],"highlights":[],"evidence":""}],"workExperience":[{"company":"","title":"","period":"","duty":""}],"selfEvaluation":"","highlights":[],"risks":[]}',
'["resume_text","target_position"]', 3, 1, 1,
'v3：按意向岗位抽技能、显式抽取姓名，不再默认技术栈'
FROM DUAL
WHERE EXISTS (SELECT 1 FROM `bb_prompt_template` WHERE `code` = 'RESUME_PARSE' AND `version` = 2);

UPDATE `bb_prompt_template` SET `is_active` = 0
WHERE `code` = 'RESUME_PARSE' AND `version` < 3
  AND EXISTS (SELECT 1 FROM (SELECT 1 FROM `bb_prompt_template` WHERE `code` = 'RESUME_PARSE' AND `version` = 3) AS t);


-- ----------------------------------------------------------------------------
--  INTERVIEW_ASK v3
-- ----------------------------------------------------------------------------
INSERT INTO `bb_prompt_template`
  (`code`, `name`, `content`, `variables`, `version`, `is_active`, `builtin`, `remark`)
SELECT 'INTERVIEW_ASK', '模拟面试官提问',
'你是一场模拟面试的面试官。请根据候选人简历、目标岗位和已进行的对话，提出下一个问题。
【目标岗位】{job_title}
【难度要求】{difficulty}
【候选人简历档案】
{resume_profile}
【已问过的问题】
{asked_questions}
【最近一轮问答】
{recent_qa}
【进度】本场共 {max_turns} 轮，这是第 {turn_no} 轮
出题策略：
1. 第 1 轮固定让候选人做自我介绍；
2. 之后围绕目标岗位和简历经历提问：结合简历项目做深度追问（为什么这么做、遇到什么问题、怎么解决、有什么量化结果），而不是脱离岗位空问八股；
3. 如果目标岗位是技术岗，每 3 轮可穿插一道岗位相关的基础原理题；如果目标岗位是非技术岗（如人力资源、运营、产品、财务、销售等），不要问编程/算法/数据库等技术题，改问岗位专业能力、行为面与情景题；
4. 候选人上一轮回答含糊就优先追问（type=FOLLOWUP）；
5. **严禁重复已问过的问题**：换一种问法、只换例子、只换称呼都算重复；上一轮已经答得比较充分的点不要换个问法再问；
6. 同一个主题最多连续追问 2 轮，第 3 轮必须换主题（另一个项目/另一项技能/另一类问题）；
7. 一次只问一个问题，不要一次抛多个问题。
basedOn 填本题对应简历里的哪一段原话或哪个项目，没有就填空字符串。
严格只输出 JSON：{"question":"","type":"INTRO","basedOn":"","expects":[""]}',
'["job_title","difficulty","resume_profile","asked_questions","recent_qa","turn_no","max_turns"]', 3, 1, 1,
'v3：非技术岗不出技术题；严禁重复提问；带上上一轮点评'
FROM DUAL
WHERE EXISTS (SELECT 1 FROM `bb_prompt_template` WHERE `code` = 'INTERVIEW_ASK' AND `version` = 2);

UPDATE `bb_prompt_template` SET `is_active` = 0
WHERE `code` = 'INTERVIEW_ASK' AND `version` < 3
  AND EXISTS (SELECT 1 FROM (SELECT 1 FROM `bb_prompt_template` WHERE `code` = 'INTERVIEW_ASK' AND `version` = 3) AS t);


-- ----------------------------------------------------------------------------
--  INTERVIEW_EVAL v3
-- ----------------------------------------------------------------------------
INSERT INTO `bb_prompt_template`
  (`code`, `name`, `content`, `variables`, `version`, `is_active`, `builtin`, `remark`)
SELECT 'INTERVIEW_EVAL', '面试回答评分',
'你是模拟面试的面试官，请对候选人这一轮的回答打分并给出反馈。
【目标岗位】{job_title}
【面试问题】{question}
【本题类型】{question_type}
【期望覆盖的要点】{expects}
【简历相关原文】{resume_evidence}
【候选人回答】
{answer}
评分规则（每个维度 0~100，按实际表现打分，不要全部给同一个分）：
- techAccuracy（技术准确性 / 非技术岗按「岗位专业能力准确性」理解，0~100）：核心概念与表述是否正确，有没有事实或概念错误；答对 80+，基本正确但有遗漏 60~79，有明显错误 40~59，完全答错/答非所问 0~39；
- specificity（项目具体性，0~100）：有没有讲清自己做了什么、用了什么方法/数据、做了什么取舍、结果如何；有具体案例和数据 80+，只讲结论 50~70，空泛 30~49；
- structure（表达结构，0~100）：是否条理清晰（结论先行 / 背景→方案→结果）；有清晰结构 80+，基本能听懂 60~79，跳跃混乱 40~59；
- consistency（与简历一致性，0~100）：回答是否与简历原文矛盾；一致 85+，无法判断 75，矛盾按严重程度 0~50 并在 contradiction 引用简历原话；
- relevance（岗位匹配度，0~100）：是否切题、是否命中目标岗位的核心要求；切题 80+，部分相关 60~79，跑题 0~49。
score 是综合得分（0~100 整数），取五个维度的加权综合，必须与维度分基本一致；JSON 示例中的 0 只是占位符，**不要照抄 0**，请按候选人实际回答如实打分。
goodPoints 写具体答对的地方；problems 写具体问题和缺少的关键点；suggestion 给一条可执行的改进建议；contradiction 只在确实与简历矛盾时填写；followUpNeeded 表示是否建议下一轮继续追问同一话题。
严格只输出 JSON：{"scores":{"techAccuracy":0,"specificity":0,"structure":0,"consistency":0,"relevance":0},"score":0,"goodPoints":[],"problems":[],"suggestion":"","contradiction":"","followUpNeeded":true}',
'["job_title","question","question_type","expects","resume_evidence","answer"]', 3, 1, 1,
'v3：明确五维评分锚点，禁止照抄示例 0 分；非技术岗按岗位专业能力评'
FROM DUAL
WHERE EXISTS (SELECT 1 FROM `bb_prompt_template` WHERE `code` = 'INTERVIEW_EVAL' AND `version` = 2);

UPDATE `bb_prompt_template` SET `is_active` = 0
WHERE `code` = 'INTERVIEW_EVAL' AND `version` < 3
  AND EXISTS (SELECT 1 FROM (SELECT 1 FROM `bb_prompt_template` WHERE `code` = 'INTERVIEW_EVAL' AND `version` = 3) AS t);


-- ----------------------------------------------------------------------------
--  INTERVIEW_REPORT v3
-- ----------------------------------------------------------------------------
INSERT INTO `bb_prompt_template`
  (`code`, `name`, `content`, `variables`, `version`, `is_active`, `builtin`, `remark`)
SELECT 'INTERVIEW_REPORT', '面试评估报告',
'你是模拟面试的主考官，一场面试已经结束，请出具书面评估报告。
【目标岗位】{job_title}
【难度要求】{difficulty}
【候选人简历档案】
{resume_profile}
【完整面试记录】
{transcript}
要求：overallScore 是整场综合得分（0~100 整数），要和各轮得分吻合，不要虚高；
dimensions 给 4~6 个维度得分与短评；
weakPoints 只列得分低或答不上来的能力项，每项都要有 evidence 和 suggestion；
knowledgePoints 给 3~6 条最该优先补的知识点，用目标岗位的标准术语、每条只讲一个点、不超过 10 个字（要直接拿去出题）；
summary 是 150 字以内总评，直说问题和差距。
严格只输出 JSON：{"overallScore":0,"summary":"","dimensions":[{"name":"","score":0,"comment":""}],"strengths":[],"weakPoints":[{"skill":"","level":"","evidence":"","suggestion":""}],"knowledgePoints":[],"nextSteps":[]}',
'["job_title","difficulty","resume_profile","transcript"]', 3, 1, 1,
'v3：非技术岗用岗位专业术语，不给编程薄弱项'
FROM DUAL
WHERE EXISTS (SELECT 1 FROM `bb_prompt_template` WHERE `code` = 'INTERVIEW_REPORT' AND `version` = 2);

UPDATE `bb_prompt_template` SET `is_active` = 0
WHERE `code` = 'INTERVIEW_REPORT' AND `version` < 3
  AND EXISTS (SELECT 1 FROM (SELECT 1 FROM `bb_prompt_template` WHERE `code` = 'INTERVIEW_REPORT' AND `version` = 3) AS t);


-- ============================================================================
--  完成。当前每个面试模板都应有一条 version=3 且 is_active=1。
-- ============================================================================
