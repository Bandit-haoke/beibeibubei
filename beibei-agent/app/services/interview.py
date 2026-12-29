"""
背备不悲 · AI 模拟面试服务

三件事：
  1. **简历解析** 文件 → 全文 → AI 抽取结构化档案（SSE 推进度，走异步任务）
  2. **面试对话** 提问 → 候选人作答 → 五维评分 → 追问（一轮一次 LLM 调用，同步返回）
  3. **评估报告** 整场记录 → 综合报告 + 薄弱知识点（供学习模块出题用）

与「学习出题」的本质区别（别再混在一起想）：
  - 学习出题考的是**材料**，答案有原文依据，客观题能 100% 程序化判分；
  - 模拟面试考的是**人**，没有标准答案，只能按维度打分，
    而且必须做一件事——**简历一致性核对**：候选人嘴上说的和简历写的对不对得上。
    这是模拟面试相对于「随便聊聊」唯一硬核的价值。

简历与学习知识库完全隔离：简历不进 Milvus、不建知识点树、不参与 RAG 检索。
只有最后一步「薄弱点 → 出题」才通过 kbId 主动跨过去。
"""

from __future__ import annotations

import json
import re
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from sqlalchemy import text

from app.config import get_settings
from app.core.logging import get_logger
from app.core.sse import EmitFn
from app.db.mysql import get_engine
from app.services.job_profile import (
    DEFAULT_JOB_TITLE,
    guess_name_from_text,
    is_non_tech,
    job_prompt_note,
)
from app.services.llm import LlmError, llm_client
from app.services.parsing import parse
from app.services.prompts import prompt_service

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
#  常量
# ---------------------------------------------------------------------------

DIFFICULTY_TEXT = {
    1: "初级（应届生 / 1 年以内）",
    2: "中级（2~4 年经验）",
    3: "高级（5 年以上 / 技术专家）",
}

VALID_TYPES = {"INTRO", "PROJECT", "TECH", "FOLLOWUP", "SCENARIO", "BEHAVIOR"}

# 简历里出现这些词 → 判定为「有风险的问点」，Mock 与真实模型都参考
RISK_HINTS = ("精通", "熟练掌握", "架构", "主导", "负责整体", "高并发", "千万级", "从 0 到 1")

RESUME_STATUS_PENDING = 0
RESUME_STATUS_PARSING = 1
RESUME_STATUS_READY = 2
RESUME_STATUS_FAILED = 3

INTERVIEW_STATUS_DRAFT = 0
INTERVIEW_STATUS_RUNNING = 1
INTERVIEW_STATUS_FINISHED = 2
INTERVIEW_STATUS_FAILED = 3

MIN_TURNS = 5
MAX_TURNS = 20


# ---------------------------------------------------------------------------
#  数据库小工具
# ---------------------------------------------------------------------------

def _json_col(value: Any) -> Any:
    """MySQL JSON 列读出来可能是 str 也可能是 dict，统一成 Python 对象。"""
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def _dumps(value: Any) -> str | None:
    """写 JSON 列：pymysql 不能直接适配 list/dict，必须先序列化。"""
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False)


def _load_resume(resume_id: int) -> dict[str, Any]:
    with get_engine().connect() as conn:
        row = conn.execute(
            text(
                "SELECT id, file_name, file_path, file_type, raw_text, char_count, "
                "       profile_json, target_position, status "
                "FROM bb_resume WHERE id = :id"
            ),
            {"id": resume_id},
        ).fetchone()
    if row is None:
        raise ValueError(f"简历不存在：#{resume_id}")
    return {
        "id": int(row[0]),
        "fileName": row[1] or "",
        "filePath": _absolute_path(row[2] or ""),
        "fileType": row[3] or "",
        "rawText": row[4] or "",
        "charCount": int(row[5] or 0),
        "profile": _json_col(row[6]) or {},
        "targetPosition": row[7] or "",
        "status": int(row[8] or 0),
    }


def _absolute_path(stored: str) -> str:
    """
    把库里存的路径变成绝对路径。

    约定：bb_resume.file_path / bb_document.file_path 里存的是**相对 upload.dir 的路径**
    （Java 侧 FileStorageService 的目录规则），所以这里必须拼回去。
    直接拿相对路径去 open() 会得到「文件不存在：0/202609/xxx.pdf」——
    这个坑踩过一次，别改回去。
    """
    if not stored:
        return ""
    path = Path(stored)
    if path.is_absolute():
        return str(path)
    return str(Path(get_settings().upload_dir) / path)


def _load_interview(interview_id: int) -> dict[str, Any]:
    with get_engine().connect() as conn:
        row = conn.execute(
            text(
                "SELECT id, resume_id, kb_id, job_title, difficulty, max_turns, "
                "       turn_count, status, total_score, summary "
                "FROM bb_interview WHERE id = :id"
            ),
            {"id": interview_id},
        ).fetchone()
    if row is None:
        raise ValueError(f"面试场次不存在：#{interview_id}")
    return {
        "id": int(row[0]),
        "resumeId": int(row[1]),
        "kbId": int(row[2]) if row[2] is not None else None,
        "jobTitle": row[3] or "",
        "difficulty": int(row[4] or 2),
        "maxTurns": int(row[5] or 10),
        "turnCount": int(row[6] or 0),
        "status": int(row[7] or 0),
        "totalScore": float(row[8]) if row[8] is not None else None,
        "summary": row[9] or "",
    }


def _load_turns(interview_id: int) -> list[dict[str, Any]]:
    with get_engine().connect() as conn:
        rows = conn.execute(
            text(
                "SELECT id, seq, role, content, question_type, based_on, expects, "
                "       score, feedback_json "
                "FROM bb_interview_turn WHERE interview_id = :id ORDER BY seq ASC, id ASC"
            ),
            {"id": interview_id},
        ).fetchall()
    return [
        {
            "id": int(r[0]),
            "seq": int(r[1]),
            "role": int(r[2]),
            "content": r[3] or "",
            "questionType": r[4] or "",
            "basedOn": r[5] or "",
            "expects": _json_col(r[6]) or [],
            "score": float(r[7]) if r[7] is not None else None,
            "feedback": _json_col(r[8]),
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
#  简历档案 → 可读文本（给 LLM 也方便 Mock 解析）
# ---------------------------------------------------------------------------

def profile_to_text(profile: dict[str, Any] | None) -> str:
    """
    把结构化档案渲染成**中文分点文本**而不是 JSON。

    这么做的原因：真实 LLM 读文本比读 JSON 更少犯格式错，
    Mock 模型也能靠「- 技能：a、b、c」这种固定格式正则抽出来。
    """
    p = profile or {}
    if not p:
        return "（未解析出结构化档案）"

    lines: list[str] = []

    def add(label: str, value: Any) -> None:
        if value in (None, "", [], {}):
            return
        if isinstance(value, list):
            value = "、".join(str(v) for v in value if str(v).strip())
            if not value:
                return
        lines.append(f"- {label}：{value}")

    add("姓名", p.get("name"))
    years = p.get("years")
    if years:
        add("工作年限", f"{years} 年")
    add("学历", p.get("education"))
    add("院校", p.get("school"))
    add("专业", p.get("major"))
    add("当前公司", p.get("currentCompany"))
    add("当前职位", p.get("currentTitle"))
    add("意向岗位", p.get("targetPosition"))
    add("技能", p.get("skills"))
    add("亮点", p.get("highlights"))
    add("自我评价", p.get("selfEvaluation"))

    projects = p.get("projects") or []
    if projects:
        lines.append("- 项目经历：")
        for i, proj in enumerate(projects, 1):
            if not isinstance(proj, dict):
                continue
            title = proj.get("name") or f"项目{i}"
            role = proj.get("role") or ""
            period = proj.get("period") or ""
            lines.append(f"  {i}. 《{title}》 角色：{role} 周期：{period}")
            stack = proj.get("techStack") or []
            if stack:
                lines.append(f"     技术栈：{'、'.join(str(s) for s in stack)}")
            for hl in (proj.get("highlights") or []):
                lines.append(f"     要点：{hl}")
            evidence = proj.get("evidence")
            if evidence:
                lines.append(f"     原文佐证：「{evidence}」")

    works = p.get("workExperience") or []
    if works:
        lines.append("- 工作经历：")
        for i, w in enumerate(works, 1):
            if not isinstance(w, dict):
                continue
            lines.append(
                f"  {i}. {w.get('company', '')} / {w.get('title', '')} "
                f"/ {w.get('period', '')}：{w.get('duty', '')}"
            )

    risks = p.get("risks") or []
    if risks:
        lines.append("- 需要面试官重点核实的点：")
        for r in risks:
            lines.append(f"  · {r}")

    return "\n".join(lines) if lines else "（未解析出结构化档案）"


def _dedup(items: list[Any], limit: int = 0) -> list[str]:
    """
    去重（忽略大小写与空格），保留首次出现的顺序。

    真实模型很容易把同一门技术写两遍：实测 DeepSeek 一次抽出 57 个「技能」，
    里面 SpringBoot、MySQL、Redis、锁机制 各出现了两次。
    不去重的话前端「技能」一栏全是噪音，后面按技能轮换提问也会重复问同一门。
    limit > 0 时只保留前 N 个（技能超过 20 个反而说明抽取粒度太细，留给面试官抓重点）。
    """
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        text = str(item).strip()
        if not text:
            continue
        key = text.lower().replace(" ", "").replace("-", "")
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out[:limit] if limit > 0 else out


def _normalize_profile(
    raw: dict[str, Any] | None, *, fallback_target: str = ""
) -> dict[str, Any]:
    """收敛 LLM 输出，缺字段补空，类型不对的强转，防止前端渲染炸掉。"""
    raw = raw or {}

    def first_text(*keys: str) -> str:
        for key in keys:
            value = raw.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    # 有的模型会把姓名放进 basicInfo / basic 之类的嵌套对象里
    nested_name = ""
    for nested_key in ("basicInfo", "basic_info", "basic", "personalInfo", "personal_info"):
        nested = raw.get(nested_key)
        if isinstance(nested, dict):
            for key in ("name", "姓名", "fullName", "full_name"):
                value = nested.get(key)
                if isinstance(value, str) and value.strip():
                    nested_name = value.strip()
                    break
        if nested_name:
            break

    name = first_text("name", "姓名", "candidateName", "candidate_name", "fullName", "full_name") or nested_name
    target_position = first_text("targetPosition", "target_position", "意向岗位", "jobTitle", "job_title")
    if not target_position:
        target_position = (fallback_target or "").strip()

    def as_list(key: str) -> list[Any]:
        value = raw.get(key)
        if isinstance(value, list):
            return [v for v in value if v not in (None, "")]
        if isinstance(value, str) and value.strip():
            return [x.strip() for x in value.replace("，", ",").split(",") if x.strip()]
        return []

    projects = []
    for item in (raw.get("projects") or []):
        if isinstance(item, str):
            projects.append({"name": item})
        elif isinstance(item, dict):
            projects.append({
                "name": str(item.get("name") or ""),
                "role": str(item.get("role") or ""),
                "period": str(item.get("period") or ""),
                "techStack": _dedup(item.get("techStack") or []),
                "highlights": _dedup(item.get("highlights") or []),
                "evidence": str(item.get("evidence") or ""),
            })

    works = []
    for item in (raw.get("workExperience") or raw.get("work_experience") or []):
        if isinstance(item, str):
            works.append({"company": item})
        elif isinstance(item, dict):
            works.append({
                "company": str(item.get("company") or ""),
                "title": str(item.get("title") or ""),
                "period": str(item.get("period") or ""),
                "duty": str(item.get("duty") or ""),
            })

    try:
        years = int(float(raw.get("years") or 0))
    except (TypeError, ValueError):
        years = 0

    return {
        "name": name,
        "years": years,
        "education": first_text("education", "学历"),
        "school": first_text("school", "院校", "学校"),
        "major": first_text("major", "专业"),
        "currentCompany": first_text("currentCompany", "current_company", "当前公司"),
        "currentTitle": first_text("currentTitle", "current_title", "当前职位"),
        "targetPosition": target_position,
        # 技能最多留 20 个：实测模型会抽到 50+ 个细碎名词，面试轮次根本覆盖不完
        "skills": _dedup(as_list("skills"), limit=20),
        "projects": projects,
        "workExperience": works,
        "selfEvaluation": str(raw.get("selfEvaluation") or ""),
        "highlights": _dedup(as_list("highlights"), limit=8),
        "risks": _dedup(as_list("risks"), limit=8),
    }


# ---------------------------------------------------------------------------
#  1. 简历解析（SSE worker）
# ---------------------------------------------------------------------------

def run_parse_resume(payload: dict[str, Any], emit: EmitFn) -> None:
    resume_id = int(payload.get("resumeId") or 0)
    if not resume_id:
        raise ValueError("缺少 resumeId")

    def report(progress: int, stage: str) -> None:
        emit("progress", {"progress": max(0, min(100, progress)), "stage": stage})

    report(3, "正在读取简历文件")
    resume = _load_resume(resume_id)
    _set_resume_status(resume_id, RESUME_STATUS_PARSING, "")

    try:
        report(10, "正在解析简历内容")
        parsed = parse(
            file_path=resume["filePath"] or None,
            file_type=resume["fileType"] or None,
            text_content=payload.get("textContent"),
            file_name=resume["fileName"],
            ocr_enabled=bool(payload.get("ocrEnabled", True)),
        )
        raw_text = (parsed.full_text or "").strip()
        if len(raw_text) < 30:
            raise ValueError(
                "简历里几乎没解析出文字。如果是扫描件/图片版 PDF，"
                "请确认 OCR 可用；或直接把简历文字粘贴进来重传。"
            )

        report(35, f"解析完成，共 {len(raw_text)} 字，正在交给 AI 抽取档案")
        _save_resume_text(resume_id, raw_text, parsed.char_count or len(raw_text))

        report(55, "AI 正在抽取结构化档案")
        target_position = (resume["targetPosition"] or "").strip()
        prompt = prompt_service.render(
            "RESUME_PARSE",
            resume_text=raw_text[:12000],
            target_position=target_position,
        )
        note = job_prompt_note(target_position, purpose="parse")
        if note:
            prompt = _append_before_json(prompt, note)
        profile_raw, result = llm_client.chat_json(
            [{"role": "user", "content": prompt}],
            task_type="RESUME_PARSE",
            biz_type="RESUME",
            biz_id=resume_id,
            temperature=0.2,
        )
        profile = _normalize_profile(profile_raw, fallback_target=target_position)
        # 模型没抽出姓名时用规则从原文兜底，避免前端一直显示「未识别」
        if not profile["name"]:
            profile["name"] = guess_name_from_text(raw_text)

        report(90, "正在保存简历档案")
        _save_resume_profile(resume_id, profile)
        _set_resume_status(resume_id, RESUME_STATUS_READY, "")

        report(100, "简历已就绪")
        emit("done", {
            "resumeId": resume_id,
            "charCount": len(raw_text),
            "profile": profile,
            "skillCount": len(profile["skills"]),
            "projectCount": len(profile["projects"]),
            "riskCount": len(profile["risks"]),
            "model": result.model,
            "tokens": result.total_tokens,
            "latencyMs": result.latency_ms,
        })
        logger.info(
            "简历 #%s 解析完成：%s 字，技能 %d 项，项目 %d 个，模型 %s",
            resume_id, len(raw_text), len(profile["skills"]),
            len(profile["projects"]), result.model,
        )
    except Exception as exc:  # noqa: BLE001
        _set_resume_status(resume_id, RESUME_STATUS_FAILED, f"{type(exc).__name__}: {exc}"[:900])
        raise


def _set_resume_status(resume_id: int, status: int, error: str) -> None:
    with get_engine().begin() as conn:
        conn.execute(
            text("UPDATE bb_resume SET status = :s, error_msg = :e WHERE id = :id"),
            {"s": status, "e": error, "id": resume_id},
        )


def _save_resume_text(resume_id: int, raw_text: str, char_count: int) -> None:
    with get_engine().begin() as conn:
        conn.execute(
            text(
                "UPDATE bb_resume SET raw_text = :t, char_count = :c WHERE id = :id"
            ),
            {"t": raw_text, "c": char_count, "id": resume_id},
        )


def _save_resume_profile(resume_id: int, profile: dict[str, Any]) -> None:
    with get_engine().begin() as conn:
        conn.execute(
            text(
                "UPDATE bb_resume SET profile_json = :p, "
                "target_position = CASE "
                "  WHEN target_position IS NULL OR target_position = '' "
                "  THEN COALESCE(NULLIF(:tp, ''), '') "
                "  ELSE target_position END "
                "WHERE id = :id"
            ),
            {"p": _dumps(profile), "tp": profile.get("targetPosition") or "", "id": resume_id},
        )


# ---------------------------------------------------------------------------
#  2. 面试对话
# ---------------------------------------------------------------------------

def start_interview(payload: dict[str, Any]) -> dict[str, Any]:
    """
    开始一场面试：生成开场问题并落库。

    面试官的第 1 个问题固定是自我介绍，但**开头那句话由 AI 自己写**，
    这样换模型时开场白的语气会跟着变，不会千篇一律。
    """
    interview_id = int(payload.get("interviewId") or 0)
    if not interview_id:
        raise ValueError("缺少 interviewId")

    interview = _load_interview(interview_id)
    if interview["status"] == INTERVIEW_STATUS_FINISHED:
        raise ValueError("这场面试已经结束了，请新建一场")
    resume = _load_resume(interview["resumeId"])
    if resume["status"] != RESUME_STATUS_READY:
        raise ValueError("这份简历还没解析成功，请先在简历库点「重新解析」")

    job_title = _resolve_job_title(interview, resume)
    question = _ask_next_question(
        interview=interview,
        resume=resume,
        turns=[],
        job_title=job_title,
    )

    with get_engine().begin() as conn:
        conn.execute(
            text(
                "INSERT INTO bb_interview_turn "
                "(interview_id, seq, role, content, question_type, based_on, expects) "
                "VALUES (:iid, 1, 1, :content, :qtype, :based, :expects)"
            ),
            {
                "iid": interview_id, "content": question["question"],
                "qtype": question["type"], "based": question["basedOn"][:300],
                "expects": _dumps(question["expects"]),
            },
        )
        conn.execute(
            text(
                "UPDATE bb_interview SET status = :s, "
                "started_at = COALESCE(started_at, NOW()), "
                "job_title = :jt, turn_count = 0 WHERE id = :id"
            ),
            {"s": INTERVIEW_STATUS_RUNNING, "jt": job_title[:100], "id": interview_id},
        )

    logger.info("面试 #%s 已开始，岗位 %s，模型 %s",
                interview_id, job_title, question.get("model", ""))
    return {"interviewId": interview_id, "jobTitle": job_title, "question": question}


def submit_answer(payload: dict[str, Any]) -> dict[str, Any]:
    """
    提交一轮回答：先评分，再决定是追问下一题还是收官。

    返回值三种情况：
      - finished=false：给了 evaluation + nextQuestion，前端接着聊
      - finished=true ：轮数用完，nextQuestion 为 null，前端转去出报告
    """
    interview_id = int(payload.get("interviewId") or 0)
    answer = (payload.get("answer") or "").strip()
    if not interview_id:
        raise ValueError("缺少 interviewId")
    if len(answer) < 2:
        raise ValueError("回答太短了，至少说一句完整的话")
    if len(answer) > 8000:
        answer = answer[:8000]

    interview = _load_interview(interview_id)
    if interview["status"] == INTERVIEW_STATUS_FINISHED:
        raise ValueError("这场面试已经结束了")
    resume = _load_resume(interview["resumeId"])
    turns = _load_turns(interview_id)

    pending = [t for t in turns if t["role"] == 1]
    if not pending:
        raise ValueError("还没有面试官提问，请先开始面试")
    last_question = pending[-1]
    if turns and turns[-1]["role"] == 2:
        raise ValueError("上一轮回答还没处理完，请稍候")

    job_title = _resolve_job_title(interview, resume)

    # ---- 评分 ----
    evaluation = _evaluate_answer(
        interview=interview, resume=resume, question=last_question,
        answer=answer, job_title=job_title,
    )
    answered_count = interview["turnCount"] + 1

    with get_engine().begin() as conn:
        conn.execute(
            text(
                "INSERT INTO bb_interview_turn "
                "(interview_id, seq, role, content, score, feedback_json) "
                "VALUES (:iid, :seq, 2, :content, :score, :feedback)"
            ),
            {
                "iid": interview_id,
                "seq": last_question["seq"] + 1,
                "content": answer,
                "score": evaluation["score"],
                "feedback": _dumps(evaluation),
            },
        )
        conn.execute(
            text("UPDATE bb_interview SET turn_count = :n WHERE id = :id"),
            {"n": answered_count, "id": interview_id},
        )

    # ---- 是否还有下一题 ----
    max_turns = max(MIN_TURNS, min(MAX_TURNS, interview["maxTurns"]))
    if answered_count >= max_turns:
        logger.info("面试 #%s 已完成 %d/%d 轮，等待生成报告",
                    interview_id, answered_count, max_turns)
        return {
            "interviewId": interview_id,
            "turnCount": answered_count,
            "maxTurns": max_turns,
            "finished": True,
            "evaluation": evaluation,
            "nextQuestion": None,
        }

    interview["turnCount"] = answered_count
    turns = _load_turns(interview_id)
    question = _ask_next_question(
        interview=interview, resume=resume, turns=turns, job_title=job_title,
    )
    with get_engine().begin() as conn:
        conn.execute(
            text(
                "INSERT INTO bb_interview_turn "
                "(interview_id, seq, role, content, question_type, based_on, expects) "
                "VALUES (:iid, :seq, 1, :content, :qtype, :based, :expects)"
            ),
            {
                "iid": interview_id, "seq": last_question["seq"] + 2,
                "content": question["question"], "qtype": question["type"],
                "based": question["basedOn"][:300], "expects": _dumps(question["expects"]),
            },
        )

    return {
        "interviewId": interview_id,
        "turnCount": answered_count,
        "maxTurns": max_turns,
        "finished": False,
        "evaluation": evaluation,
        "nextQuestion": question,
    }


def finish_interview(payload: dict[str, Any]) -> dict[str, Any]:
    """生成整场评估报告，并把薄弱知识点回写（供学习模块出题）。"""
    interview_id = int(payload.get("interviewId") or 0)
    if not interview_id:
        raise ValueError("缺少 interviewId")

    interview = _load_interview(interview_id)
    resume = _load_resume(interview["resumeId"])
    turns = _load_turns(interview_id)

    answers = [t for t in turns if t["role"] == 2]
    if not answers:
        raise ValueError("还没有回答记录，无法生成报告")

    job_title = _resolve_job_title(interview, resume)
    transcript = _build_transcript(turns)
    prompt = prompt_service.render(
        "INTERVIEW_REPORT",
        job_title=job_title,
        difficulty=DIFFICULTY_TEXT.get(interview["difficulty"], "中级（2~4 年经验）"),
        resume_profile=profile_to_text(resume["profile"]),
        transcript=transcript,
    )
    prompt = _append_before_json(prompt, job_prompt_note(job_title, purpose="report"))
    raw, result = llm_client.chat_json(
        [{"role": "user", "content": prompt}],
        task_type="INTERVIEW_REPORT",
        biz_type="INTERVIEW",
        biz_id=interview_id,
        temperature=0.3,
    )
    report = _normalize_report(raw, turns)

    with get_engine().begin() as conn:
        conn.execute(
            text(
                "UPDATE bb_interview SET status = :s, total_score = :score, "
                "summary = :summary, report_json = :report, finished_at = NOW() "
                "WHERE id = :id"
            ),
            {
                "s": INTERVIEW_STATUS_FINISHED,
                "score": report["overallScore"],
                "summary": report["summary"][:600],
                "report": _dumps(report),
                "id": interview_id,
            },
        )

    logger.info("面试 #%s 报告生成完成：总分 %.1f，薄弱知识点 %d 个",
                interview_id, report["overallScore"], len(report["knowledgePoints"]))
    return {
        "interviewId": interview_id,
        "report": report,
        "model": result.model,
        "latencyMs": result.latency_ms,
    }


# ---------------------------------------------------------------------------
#  2.1 提问
# ---------------------------------------------------------------------------

def _resolve_job_title(interview: dict[str, Any], resume: dict[str, Any]) -> str:
    """目标岗位优先级：本场面试填的 > 简历意向岗位 > 档案里的意向岗位 > 通用岗位。"""
    profile = resume.get("profile") or {}
    return (
        (interview.get("jobTitle") or "").strip()
        or (resume.get("targetPosition") or "").strip()
        or str(profile.get("targetPosition") or "").strip()
        or DEFAULT_JOB_TITLE
    )


def _append_before_json(prompt: str, extra: str) -> str:
    """把补充约束插到「严格只输出 JSON」之前，保持 JSON 输出要求仍在最后。"""
    extra = (extra or "").strip()
    if not extra:
        return prompt
    marker = "严格只输出 JSON"
    idx = prompt.find(marker)
    if idx == -1:
        return prompt + "\n\n" + extra
    return prompt[:idx] + extra + "\n" + prompt[idx:]


def _normalize_question_text(text: str) -> str:
    return re.sub(r"[\s，。？！、；：,.?!;:（）()\[\]【】\"'“”‘’]", "", str(text or "")).lower()


def _is_similar_question(a: str, b: str) -> bool:
    """判断两个问题是否重复。先做归一化精确比较，再用字面相似度兜底。"""
    na, nb = _normalize_question_text(a), _normalize_question_text(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if len(na) >= 8 and len(nb) >= 8 and (na in nb or nb in na):
        return True
    # 2-gram Jaccard + SequenceMatcher 双阈值，防止「换汤不换药」的近似重复
    ga = {na[i:i + 2] for i in range(max(0, len(na) - 1))}
    gb = {nb[i:i + 2] for i in range(max(0, len(nb) - 1))}
    jaccard = len(ga & gb) / max(1, len(ga | gb))
    ratio = SequenceMatcher(None, na, nb).ratio()
    return jaccard >= 0.62 or ratio >= 0.75


def _last_evaluation_hint(turns: list[dict[str, Any]]) -> str:
    """把上一轮评分/点评带给面试官，决定要不要追问以及追问什么。"""
    for t in reversed(turns):
        if t["role"] != 2:
            continue
        fb = t.get("feedback") or {}
        if not isinstance(fb, dict) or not fb:
            return ""
        parts: list[str] = []
        if t.get("score") is not None:
            parts.append(f"上一轮得分 {t['score']:.0f}")
        parts.append("是否建议追问：" + ("是" if fb.get("followUpNeeded") else "否"))
        problems = fb.get("problems") or []
        if problems:
            parts.append("暴露的问题：" + "；".join(str(p) for p in problems[:3]))
        suggestion = str(fb.get("suggestion") or "").strip()
        if suggestion:
            parts.append("改进建议：" + suggestion[:120])
        if fb.get("contradiction"):
            parts.append("与简历矛盾：" + str(fb["contradiction"])[:120])
        return "\n".join(parts)
    return ""


_GENERIC_FALLBACK_QUESTIONS = [
    "请结合你最近的一段经历，讲一个你最有成就感的案例，重点说说你是怎么做的、结果如何。",
    "讲一次你在时间很紧的情况下同时处理多项任务的经历，你是怎么安排优先级的？",
    "请分享一次你和他人意见不一致的经历，你是如何沟通并推动问题解决的？",
    "说一件你曾经做过但结果不理想的事情，你从中总结了什么？如果重来会怎么做？",
    "你为什么认为自己适合这个岗位？你觉得自己目前最需要提升的一点是什么？",
]


def _fallback_question(
    *, profile: dict[str, Any], asked: list[str], job_title: str, turn_no: int
) -> dict[str, Any]:
    """模型连续给出重复问题时的兜底题：挑一个没问过的技能/项目，或通用题。"""
    candidates: list[tuple[str, str]] = []
    for proj in (profile.get("projects") or []):
        if isinstance(proj, dict) and proj.get("name"):
            name = str(proj["name"])
            candidates.append((
                f"简历里的《{name}》你具体负责哪一部分？其中最大的挑战是什么，最后怎么解决的？",
                "PROJECT",
            ))
    for skill in (profile.get("skills") or []):
        skill = str(skill).strip()
        if not skill:
            continue
        if is_non_tech(job_title):
            candidates.append((
                f"你提到了「{skill}」方面的能力，请举一个具体例子说明你是怎么运用的，结果如何？",
                "BEHAVIOR",
            ))
        else:
            candidates.append((
                f"你在项目里是如何使用 {skill} 的？遇到过什么问题，怎么解决的？",
                "TECH",
            ))
    for q in _GENERIC_FALLBACK_QUESTIONS:
        candidates.append((q, "BEHAVIOR"))
    for question, qtype in candidates:
        if not any(_is_similar_question(question, old) for old in asked):
            return {
                "question": question,
                "type": qtype,
                "basedOn": "",
                "expects": [],
                "turnNo": turn_no,
                "model": "fallback",
            }
    # 理论上不会走到这里（asked 不可能覆盖所有候选）；真到了就加序号区分
    base = _GENERIC_FALLBACK_QUESTIONS[(max(1, turn_no) - 1) % len(_GENERIC_FALLBACK_QUESTIONS)]
    return {
        "question": f"{base}（第 {turn_no} 题，请换一个角度回答）",
        "type": "BEHAVIOR",
        "basedOn": "",
        "expects": [],
        "turnNo": turn_no,
        "model": "fallback",
    }


def _ask_next_question(
    *, interview: dict[str, Any], resume: dict[str, Any],
    turns: list[dict[str, Any]], job_title: str,
) -> dict[str, Any]:
    asked = [t["content"] for t in turns if t["role"] == 1]
    recent = _recent_qa(turns)
    hint = _last_evaluation_hint(turns)
    if hint:
        recent = f"{recent}\n【上一轮评分与点评】\n{hint}" if recent else f"【上一轮评分与点评】\n{hint}"
    turn_no = len([t for t in turns if t["role"] == 2]) + 1

    profile = resume["profile"] or {}
    base_note = job_prompt_note(job_title, purpose="ask")
    question = ""
    qtype = ""
    based_on = ""
    expects: list[str] = []
    model_name = ""

    duplicate_of = ""
    for attempt in range(3):
        prompt = prompt_service.render(
            "INTERVIEW_ASK",
            job_title=job_title,
            difficulty=DIFFICULTY_TEXT.get(interview["difficulty"], "中级（2~4 年经验）"),
            resume_profile=profile_to_text(profile),
            asked_questions=("\n".join(f"{i + 1}. {q}" for i, q in enumerate(asked))
                             if asked else "（还没有问过任何问题，这是第一题）"),
            recent_qa=recent or "（这是第一轮，没有上一轮问答）",
            turn_no=turn_no,
            max_turns=interview["maxTurns"],
        )
        prompt = _append_before_json(prompt, base_note)
        if duplicate_of:
            prompt = _append_before_json(
                prompt,
                "\n【去重提醒（必须遵守）】\n"
                f"你上一版拟的问题「{duplicate_of}」与【已问过的问题】重复或高度相似。"
                "请彻底换一个主题或考察角度重新出题，换一种问法也算重复。\n",
            )
        raw, result = llm_client.chat_json(
            [{"role": "user", "content": prompt}],
            task_type="INTERVIEW_ASK",
            biz_type="INTERVIEW",
            biz_id=interview["id"],
            temperature=0.8 if attempt else 0.7,
        )
        candidate = str(raw.get("question") or "").strip()
        if len(candidate) < 4:
            if attempt < 2:
                continue
            raise LlmError("面试官没能给出有效问题，请检查模型配置后重试")
        dup = next((q for q in asked if _is_similar_question(candidate, q)), "")
        question = candidate
        qtype = str(raw.get("type") or "").strip().upper()
        based_on = str(raw.get("basedOn") or raw.get("based_on") or "")[:300]
        raw_expects = raw.get("expects") or []
        if isinstance(raw_expects, str):
            raw_expects = [raw_expects]
        expects = _dedup([str(e) for e in raw_expects if str(e).strip()])[:8]
        model_name = result.model
        if not dup:
            duplicate_of = ""
            break
        duplicate_of = candidate
    else:
        logger.info(
            "面试 #%s 第 %s 题模型连续给出重复问题，使用兜底题（job=%s）",
            interview["id"], turn_no, job_title,
        )
        fb = _fallback_question(profile=profile, asked=asked, job_title=job_title, turn_no=turn_no)
        question = fb["question"]
        qtype = fb["type"]
        based_on = fb["basedOn"]
        expects = fb["expects"]
        model_name = fb["model"]

    if qtype not in VALID_TYPES:
        qtype = "INTRO" if turn_no == 1 else "PROJECT"
    if is_non_tech(job_title) and qtype == "TECH":
        # 非技术岗绝不产出「原理考察」类型；模型硬标 TECH 时按行为面展示
        qtype = "BEHAVIOR"

    return {
        "question": question,
        "type": qtype,
        "basedOn": based_on,
        "expects": expects,
        "turnNo": turn_no,
        "model": model_name,
    }


def _recent_qa(turns: list[dict[str, Any]]) -> str:
    """只取最近一轮问答，避免 prompt 随轮次线性膨胀。"""
    qa: list[str] = []
    for t in reversed(turns):
        if t["role"] == 2:
            qa.insert(0, f"候选人：{t['content']}")
        elif t["role"] == 1:
            qa.insert(0, f"面试官：{t['content']}")
            break
    return "\n".join(qa)


# ---------------------------------------------------------------------------
#  2.2 评分
# ---------------------------------------------------------------------------

_SCORE_KEYS = ("techAccuracy", "specificity", "structure", "consistency", "relevance")

_SCORE_KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "techAccuracy": (
        "techaccuracy", "tech_accuracy", "tech", "技术准确性", "技术准确度",
        "专业准确性", "岗位专业能力", "专业能力", "准确性",
    ),
    "specificity": (
        "specificity", "项目具体性", "具体性", "具体程度", "细节", "项目细节",
    ),
    "structure": (
        "structure", "表达结构", "结构性", "结构", "条理性", "逻辑性",
    ),
    "consistency": (
        "consistency", "与简历一致性", "一致性", "简历一致性", "简历匹配",
    ),
    "relevance": (
        "relevance", "岗位匹配度", "匹配度", "相关性", "切题", "岗位相关性",
    ),
}


def _to_number(value: Any) -> float | None:
    """把模型可能返回的各种分数写法统一成 float：85 / '85分' / '85/100' / {'score': 85}。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, dict):
        for key in ("score", "value", "分", "得分"):
            if key in value:
                return _to_number(value.get(key))
        return None
    if isinstance(value, str):
        m = re.search(r"-?\d+(?:\.\d+)?", value.replace("，", ","))
        if m:
            try:
                return float(m.group(0))
            except ValueError:
                return None
    return None


def _match_score_key(key: str) -> str | None:
    lowered = re.sub(r"[\s_-]+", "", str(key)).lower()
    if lowered in {k.lower() for k in _SCORE_KEYS}:
        for canonical in _SCORE_KEYS:
            if lowered == canonical.lower():
                return canonical
    for canonical, aliases in _SCORE_KEY_ALIASES.items():
        for alias in aliases:
            alias_norm = re.sub(r"[\s_-]+", "", alias).lower()
            if alias_norm and (alias_norm in lowered or lowered in alias_norm):
                return canonical
    return None


def _extract_scores(raw: dict[str, Any]) -> dict[str, float | None]:
    scores: dict[str, float | None] = {k: None for k in _SCORE_KEYS}
    scores_raw = raw.get("scores") or raw.get("score_detail") or raw.get("scoreDetail")
    if isinstance(scores_raw, dict):
        for key, value in scores_raw.items():
            canonical = _match_score_key(key)
            if canonical and scores[canonical] is None:
                scores[canonical] = _to_number(value)
    elif isinstance(scores_raw, list):
        for item in scores_raw:
            if not isinstance(item, dict):
                continue
            name = item.get("name") or item.get("key") or item.get("dimension") or ""
            canonical = _match_score_key(str(name))
            if canonical and scores[canonical] is None:
                scores[canonical] = _to_number(item.get("score", item.get("value")))
    # 顶层直接平铺五个维度的情况（部分模型会这么输出）
    for key, value in raw.items():
        if key in ("scores", "score_detail", "scoreDetail"):
            continue
        canonical = _match_score_key(key)
        if canonical and scores[canonical] is None:
            scores[canonical] = _to_number(value)
    return scores


def _evaluate_answer(
    *, interview: dict[str, Any], resume: dict[str, Any],
    question: dict[str, Any], answer: str, job_title: str,
) -> dict[str, Any]:
    prompt = prompt_service.render(
        "INTERVIEW_EVAL",
        job_title=job_title,
        question=question["content"],
        question_type=question["questionType"] or "PROJECT",
        expects=_dumps(question["expects"]) if question["expects"] else "（未指定）",
        resume_evidence=question["basedOn"] or "（本题不是针对简历某一段提的）",
        answer=answer,
    )
    prompt = _append_before_json(prompt, job_prompt_note(job_title, purpose="eval"))
    raw, result = llm_client.chat_json(
        [{"role": "user", "content": prompt}],
        task_type="INTERVIEW_EVAL",
        biz_type="INTERVIEW",
        biz_id=interview["id"],
        temperature=0.2,
    )
    if not isinstance(raw, dict):
        raw = {}

    dimension_labels = {
        "techAccuracy": "岗位专业能力" if is_non_tech(job_title) else "技术准确性",
        "specificity": "项目具体性",
        "structure": "表达结构",
        "consistency": "与简历一致性",
        "relevance": "岗位匹配度",
    }

    raw_scores = _extract_scores(raw)
    score = _to_number(raw.get("score"))
    if score is None:
        score = _to_number(raw.get("totalScore") or raw.get("total_score"))
    score = 0.0 if score is None else round(max(0.0, min(100.0, score)), 1)

    values = {k: v for k, v in raw_scores.items() if v is not None}
    # 模型只给了总分没给分项（或分项全是 0 占位）时，用总分填充，不要显示五个 0
    if score > 0 and (not values or all(v == 0 for v in values.values())):
        values = {k: score for k in _SCORE_KEYS}
    if score <= 0 and values:
        # 只给了分项没给总分时，按五维加权平均兜底
        weights = {"techAccuracy": 0.3, "specificity": 0.25, "structure": 0.15,
                   "consistency": 0.15, "relevance": 0.15}
        total_w = sum(weights[k] for k in values)
        score = round(sum(values[k] * weights[k] for k in values) / max(total_w, 1e-6), 1)
    elif score > 0:
        # 缺失的维度用总分补，避免雷达图出现 0 分缺口
        for k in _SCORE_KEYS:
            if k not in values:
                values[k] = score

    scores = {
        k: round(max(0.0, min(100.0, float(values.get(k, 0.0)))), 1)
        for k in _SCORE_KEYS
    }

    return {
        "score": score,
        "scores": scores,
        "dimensionLabels": dimension_labels,
        "goodPoints": _str_list(raw.get("goodPoints") or raw.get("good_points") or raw.get("优点")),
        "problems": _str_list(raw.get("problems") or raw.get("问题")),
        "suggestion": str(raw.get("suggestion") or raw.get("建议") or ""),
        "contradiction": str(raw.get("contradiction") or raw.get("矛盾") or ""),
        "followUpNeeded": bool(raw.get("followUpNeeded", raw.get("follow_up_needed", False))),
        "model": result.model,
    }


# ---------------------------------------------------------------------------
#  2.3 报告
# ---------------------------------------------------------------------------

def _normalize_report(raw: dict[str, Any] | None, turns: list[dict[str, Any]]) -> dict[str, Any]:
    raw = raw or {}

    overall = _clamp_score(raw.get("overallScore") or raw.get("overall_score"))
    if overall <= 0:
        # 兜底：用各轮平均分，总比显示 0 强
        per_turn = [t["score"] for t in turns if t["role"] == 2 and t["score"] is not None]
        overall = round(sum(per_turn) / len(per_turn), 1) if per_turn else 0.0

    dimensions = []
    for item in (raw.get("dimensions") or []):
        if isinstance(item, dict):
            dimensions.append({
                "name": str(item.get("name") or ""),
                "score": _clamp_score(item.get("score")),
                "comment": str(item.get("comment") or ""),
            })

    weak_points = []
    for item in (raw.get("weakPoints") or raw.get("weak_points") or []):
        if isinstance(item, str):
            weak_points.append({"skill": item, "level": "", "evidence": "", "suggestion": ""})
        elif isinstance(item, dict):
            weak_points.append({
                "skill": str(item.get("skill") or ""),
                "level": str(item.get("level") or ""),
                "evidence": str(item.get("evidence") or ""),
                "suggestion": str(item.get("suggestion") or ""),
            })

    knowledge_points = _str_list(raw.get("knowledgePoints") or raw.get("knowledge_points"))
    if not knowledge_points:
        # 模型没给知识点时，用薄弱项的技能名兜底 —— 联动出题必须有东西可用
        knowledge_points = [w["skill"] for w in weak_points if w["skill"]][:6]

    return {
        "overallScore": overall,
        "summary": str(raw.get("summary") or ""),
        "dimensions": dimensions,
        "strengths": _str_list(raw.get("strengths")),
        "weakPoints": weak_points,
        "knowledgePoints": knowledge_points[:8],
        "nextSteps": _str_list(raw.get("nextSteps") or raw.get("next_steps")),
        "turnScores": [
            {"seq": t["seq"], "score": t["score"]}
            for t in turns if t["role"] == 2
        ],
    }


def _build_transcript(turns: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for t in turns:
        if t["role"] == 1:
            head = f"【面试官·{t['questionType'] or 'PROJECT'}】"
            if t["basedOn"]:
                head += f"（针对简历：{t['basedOn']}）"
            lines.append(f"{head}\n{t['content']}")
        else:
            score = f"（本轮得分 {t['score']:.0f}）" if t["score"] is not None else ""
            lines.append(f"【候选人】{score}\n{t['content']}")
            problems = (t["feedback"] or {}).get("problems") or []
            if problems:
                lines.append("  面试官观察：" + "；".join(str(p) for p in problems[:3]))
    return "\n\n".join(lines)


# ---------------------------------------------------------------------------
#  工具
# ---------------------------------------------------------------------------

def _clamp_score(value: Any) -> float:
    score = _to_number(value)
    if score is None:
        return 0.0
    return round(max(0.0, min(100.0, score)), 1)


def _str_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v) for v in value if str(v).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []
