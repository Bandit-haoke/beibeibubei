"""
背备不悲 · 面经服务

把一段「真实发生过的面试录音」整理成面经，流程四步：

  1. 长音频转写
       - 优先：讯飞【语音转写 LFASR】，单文件最长 5 小时，且带原生角色分离
       - 降级：已配置的【语音听写 iat】（单会话 60 秒上限，按 35 秒切段）
     LFASR 未开通时（错误码 26601/26625/26633）自动降级，不阻断功能。

  2. 说话人角色判定
       - LFASR 路径：引擎给出 speaker 编号，用大模型判断哪个编号是面试官
       - 降级路径：没有说话人信息，用大模型按内容逐句推断

  3. 口语清洗
       - 本地正则：去语气词（嗯/啊/额/那个）、去 3 连重复、去重复标点
       - 大模型：去口头禅、修口误与自我纠正，保留技术细节不动

  4. 生成面经
       - 问题清单（问题 + 回答要点 + 分类）
       - 经验点、总览、Markdown 正文

设计取舍：整条流水线写成同步风格 —— pymilvus、httpx 都是同步的，
用 app.core.sse.stream_from_worker 起子线程跑，不需要为了 SSE 改成 async。
唯一必须 async 的是语音听写的 WebSocket 调用，用 asyncio.run 单独包一层。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text

from app.config import get_settings
from app.core.logging import get_logger
from app.core.sse import EmitFn, ProgressReporter
from app.db.mysql import get_engine
from app.services.asr import (
    SILENCE_RMS,
    AsrUnavailable,
    IAT_SAMPLE_RATE,
    _audio_level,
    _similarity,
    _split_pcm,
    _transcribe_segment,
    resolve_xfyun_credentials,
    transcode_to_pcm16k,
)
from app.services.llm import llm_client
from app.services.prompts import prompt_service

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
#  常量
# ---------------------------------------------------------------------------

LFASR_BASE = "https://raasr.xfyun.cn/api"
LFASR_SLICE_BYTES = 10 * 1024 * 1024      # 官方建议 10M 一片
LFASR_POLL_SECONDS = 8                    # 轮询间隔，官方建议 10 分钟，但本工具要实时反馈
LFASR_MAX_WAIT_SECONDS = 60 * 60          # 最长等 1 小时（官方 SLA 上限 5 小时，这里保守）
LFASR_DONE_STATUS = 9                     # 转写结果上传完成

# 录音格式白名单（与讯飞语音转写支持的格式一致）
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".flac", ".opus", ".aac", ".ogg", ".wma", ".amr"}

NOTE_STATUS_PENDING = 0
NOTE_STATUS_TRANSCRIBING = 1
NOTE_STATUS_TRANSCRIBED = 2
NOTE_STATUS_SUMMARIZING = 3
NOTE_STATUS_DONE = 4
NOTE_STATUS_FAILED = 9

ROLE_INTERVIEWER = 1
ROLE_ME = 2

# 引擎无法判断时的兜底：归到候选人，宁可多算一句回答，也不要凭空造一个问题
ROLE_FALLBACK = ROLE_ME


# ---------------------------------------------------------------------------
#  本地口语清洗
# ---------------------------------------------------------------------------

# 只匹配「独立出现」的语气词：前后必须是标点/空白，或者句首句尾。
# 不能无脑全局替换 —— "真的啊" 里的 "啊" 是有语气的，
# "啊哈" 里的 "啊" 是构词的一部分，全局替换会把句子改味。
#
# 「哈」故意不在列表里：笑声是有情绪信息的，不属于"无意义填充"。
_FILLER_TOKENS = [
    # 单字语气词
    "嗯", "呃", "额", "哦", "唔", "唉", "诶", "哎", "噢", "喔",
    "啊", "呀", "哇", "呐", "咧", "咦", "嗨",
    # 口头禅
    "那个", "这个", "就是说", "然后就是", "怎么说呢", "对吧", "是吧",
    "你知道吧", "你懂我意思吧", "反正吧", "对不对",
    # 追加：面试口语里高频但无信息量的收尾语
    "然后呢", "这个呢", "那个呢", "所以说呢", "那样子", "这个样子",
    "好吧", "行吧", "懂吧", "对吧对吧",
]

# 边界字符集。
#
# ⚠️ 这里踩过一个坑：直接用 "[" + 字符 + "]" 拼字符类，如果字符里含 `]`，
# 字符类会**提前闭合**，后面的内容变成必须匹配的字面量。
# 当时的结果是 lookbehind 变成两字符宽，只有句首（^）那个分支还能命中 ——
# 表现出来就是"一句话里只去掉了第一个语气词"。
# 所以这里一律用 re.escape 转义，并且不含 `[`/`]` 这两个字符（本来也不需要）。
_BOUNDARY_LITERALS = "，。！？、；：…—·～~,.!?;:\"'“”‘’（）()【】{}《》<>"
_BOUNDARY_CLASS = "[" + re.escape(_BOUNDARY_LITERALS) + r"\s]"

_FILLER_RE = re.compile(
    r"(?:(?<=^)|(?<=" + _BOUNDARY_CLASS + r"))"
    r"(" + "|".join(sorted(_FILLER_TOKENS, key=len, reverse=True)) + r")"
    r"(?=" + _BOUNDARY_CLASS + r"|$)"
)

# 同一个中文字连续 3 次以上：我我我 -> 我、哈哈哈 -> 哈。
#
# ⚠️ 必须限定为 CJK 字符，不能用 `(.)\1{2,}`：
# 那样会把 "QPS 大概 3000 左右" 里的 "000" 也折叠成一个 0，
# 数字是技术内容里最不能动的东西 —— 这种错误还不会报错，只会静默改错。
_STUTTER_CHAR_RE = re.compile(r"([\u4e00-\u9fff])\1{2,}")

# 常见的"叠词式结巴"：这个这个 -> 这个、就是就是 -> 就是。
# 只处理这些固定词，不敢用 `(.{2})\1` 这种通配 ——
# "研究研究"、"看看"、"试试" 都是正常说法，通配会把它们改坏。
_STUTTER_WORDS = [
    "就是", "这个", "那个", "我们", "你们", "然后", "因为", "所以",
    "但是", "其实", "可能", "应该", "觉得", "知道", "进行", "的话",
]
_STUTTER_WORD_RE = re.compile("(" + "|".join(_STUTTER_WORDS) + r")\1+")

# 重复标点：，，。 -> ，
_DUP_PUNCT_RE = re.compile(r"([，。！？、；：])\1+")
_SPACES_RE = re.compile(r"[ \t\u3000]{2,}")
# 句首残留的孤立标点（含省略号、破折号）
_LEADING_PUNCT_RE = re.compile(r"^[，。、；：！？…—～·\s]+")


# 句中的「纯语气字」，无条件删除。
#
# ⚠️ 为什么敢无条件删：这几个字在中文技术表达里几乎不可能是一个实词的一部分。
#
# ⚠️ 为什么**不含「额」**：「额」是「额度 / 余额 / 名额 / 金额 / 总额」的常用字，
#    无条件删会把「额度」变成「度」、「余额」变成「余」——
#    这是**静默改错**，比留着语气词严重得多。所以要删「额」只能靠边界规则（见 _FILLER_RE）。
_MID_FILLER_RE = re.compile(r"[嗯呃唔诶哎唉噢喔]+")

# 「啊 / 哦 / 呀 / 哪 / 啦」夹在两个汉字之间时基本是语气词（"这个啊我" → "这个我"）。
# 用「两侧都是汉字」的夹心条件，避免碰到「啊」开头的专有词。
_SANDWICH_FILLER_RE = re.compile(r"(?<=[\u4e00-\u9fff])[啊哦呀哪啦](?=[\u4e00-\u9fff])")


def clean_text_locally(raw: str) -> tuple[str, list[str]]:
    """
    确定性的本地清洗。返回 (清洗后文本, 被去掉的词)。

    这一步不依赖大模型，所以永远会执行 —— 即使大模型调用失败，
    输出也不会是一堆"嗯嗯啊啊"。

    顺序有讲究，按「先合并再删除」来：
      1. 先去结巴（我我我 → 我），否则"啊啊啊"这种会被当成一个整体，
         删不掉（它前面是句首、后面却还是"啊"，不满足边界条件）；
      2. 再删语气词，此时它们已经独立成词，边界条件才成立；
      3. 最后收拾重复标点和句首孤立的标点。
    """
    if not raw:
        return "", []

    removed: list[str] = []
    text_value = raw

    # 1. 结巴
    for match in _STUTTER_CHAR_RE.finditer(text_value):
        removed.append(match.group(0))
    text_value = _STUTTER_CHAR_RE.sub(r"\1", text_value)

    for match in _STUTTER_WORD_RE.finditer(text_value):
        removed.append(match.group(0))
    text_value = _STUTTER_WORD_RE.sub(r"\1", text_value)

    # 2. 语气词 / 口头禅（边界位置）
    for match in _FILLER_RE.finditer(text_value):
        removed.append(match.group(1))
    text_value = _FILLER_RE.sub("", text_value)

    # 2b. 语气词（句中位置）
    #
    # 为什么还要单独一遍：上面 _FILLER_RE 只在「句首 / 标点旁」生效，
    # 而真实口语里语气词大量出现在句子中间：
    #     「我觉得这个呃就是说我当时啊做了个……」
    # "呃"前面是"个"、后面是"就"，两侧都不是边界，上面那条规则完全命中不了。
    # 这就是"清洗完还是一堆嗯嗯啊啊"的根因。
    for match in _MID_FILLER_RE.finditer(text_value):
        removed.append(match.group(0))
    text_value = _MID_FILLER_RE.sub("", text_value)

    for match in _SANDWICH_FILLER_RE.finditer(text_value):
        removed.append(match.group(0))
    text_value = _SANDWICH_FILLER_RE.sub("", text_value)

    # 3. 标点
    text_value = _DUP_PUNCT_RE.sub(r"\1", text_value)
    text_value = _SPACES_RE.sub(" ", text_value)
    text_value = _LEADING_PUNCT_RE.sub("", text_value).strip()

    deduped: list[str] = []
    for item in removed:
        if item not in deduped:
            deduped.append(item)
    return text_value, deduped


# ---------------------------------------------------------------------------
#  凭据
# ---------------------------------------------------------------------------

@dataclass
class LfasrCredentials:
    app_id: str
    secret_key: str
    source: str
    base_url: str = LFASR_BASE


@dataclass
class Utterance:
    """一句转写结果（转写阶段还不知道谁是面试官）。"""

    seq: int
    text: str
    start_ms: int = 0
    end_ms: int = 0
    speaker_id: int = 0          # 0 = 引擎没给（降级路径）
    role: int = 0                # 1 面试官 2 我；0 = 待判定
    clean_text: str = ""
    removed_words: str = ""
    question_type: str = ""
    sentences: list[str] = field(default_factory=list)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def resolve_lfasr_credentials() -> LfasrCredentials | None:
    """
    找【语音转写】专用的凭据。

    讯飞每个服务有各自的 APIKey/APISecret，所以优先找专门配置的那条：
      1. ASR 能力、vendor = xfyun_lfasr
      2. ASR 能力、base_url 里含 raasr（用户自己填的也算）
      3. 退回语音听写那条凭据试一把（部分账号两个服务共用一个 secret）
    都找不到就返回 None，调用方自动走降级。
    """
    sql = text(
        "SELECT id, name, vendor, base_url, app_id, api_key_enc, api_secret_enc "
        "FROM bb_ai_provider "
        "WHERE capability LIKE '%ASR%' AND enabled = 1 "
        "ORDER BY priority ASC, id ASC"
    )
    try:
        with get_engine().connect() as conn:
            rows = conn.execute(sql).fetchall()
    except Exception as exc:  # noqa: BLE001
        logger.warning("查询语音转写凭据失败：%s", exc)
        return None

    if not rows:
        return None

    from app.services.asr import _row_to_credentials  # 复用同一套解密逻辑

    dedicated: list[Any] = []
    fallback: list[Any] = []
    for row in rows:
        vendor = (row[2] or "").lower()
        base_url = (row[3] or "").lower()
        if vendor == "xfyun_lfasr" or "raasr" in base_url:
            dedicated.append(row)
        elif vendor == "xfyun":
            fallback.append(row)

    for ordered, is_dedicated in ((dedicated, True), (fallback, False)):
        for row in ordered:
            try:
                # 列顺序必须重排，见 resolve_ost_credentials 里的说明。
                # 不重排的话 app_id 会变成"厂商名"，服务端回 26601，
                # 会让人误以为"语音转写服务没开通"，白白排查半天。
                cred = _row_to_credentials(
                    (row[1], row[4], row[5], row[6], row[3]),
                    source=f"AI 配置（{row[1]}）",
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("解密语音转写凭据失败 provider=%s：%s", row[0], exc)
                continue
            if cred.app_id and cred.api_secret:
                suffix = "（语音转写专用）" if is_dedicated else "（复用语音听写凭据）"
                # 只有「专用配置」才采信它自己填的 Base URL。
                # 复用语音听写凭据时，那一行的 base_url 是 wss://iat-api.xfyun.cn/v2/iat，
                # 拿它去请求会拼出 wss://iat-api.xfyun.cn/v2/iat/prepare 得到 403，
                # 把真正的原因（服务未开通 = 26601）遮掉了，排查时非常误导。
                base_url = LFASR_BASE
                if is_dedicated:
                    base_url = (row[3] or "").rstrip("/") or LFASR_BASE
                return LfasrCredentials(
                    app_id=cred.app_id,
                    secret_key=cred.api_secret,
                    source=cred.source + suffix,
                    base_url=base_url,
                )
    return None


# ---------------------------------------------------------------------------
#  讯飞语音转写 LFASR
# ---------------------------------------------------------------------------

def _signa(app_id: str, secret_key: str, ts: str) -> str:
    """signa = base64(HmacSHA1(MD5(app_id + ts), secret_key))，已用官方测试向量校验。"""
    digest = hashlib.md5((app_id + ts).encode("utf-8")).hexdigest()
    mac = hmac.new(secret_key.encode("utf-8"), digest.encode("utf-8"), hashlib.sha1)
    return base64.b64encode(mac.digest()).decode("utf-8")


class _SliceIdGenerator:
    """官方文档给的 slice_id 生成器：aaaaaaaaaa, aaaaaaaaab, ..."""

    def __init__(self) -> None:
        self._ch = "aaaaaaaaa`"

    def next(self) -> str:
        ch = self._ch
        j = len(ch) - 1
        while j >= 0:
            cj = ch[j]
            if cj != "z":
                ch = ch[:j] + chr(ord(cj) + 1) + ch[j + 1:]
                break
            ch = ch[:j] + "a" + ch[j + 1:]
            j -= 1
        self._ch = ch
        return ch


def _lfasr_error_text(err_no: int | None, failed: str) -> str:
    """把讯飞错误码翻译成能直接照着做的提示。"""
    hints = {
        26601: "应用信息非法。多半是这个讯飞应用没有开通【语音转写】服务，"
               "或该服务的 APISecret 与语音听写不同（讯飞每个服务的密钥是各自独立的）。",
        26625: "语音转写的可用时长不足。请到讯飞控制台【语音转写】页面领取免费额度或购买。",
        26633: "语音转写的可用时长不足（音频时长校验阶段）。请到讯飞控制台补充额度。",
        26607: "该语种未授权，请到讯飞控制台添加。",
        26622: "音频时长超限（上限 5 小时）。",
        26623: "音频格式不支持，请用 mp3/wav/m4a/flac/opus。",
        26631: "音频文件超过 500MB 上限。",
        26604: "获取结果次数超过上限（100 次）。",
        26603: "接口访问频率受限，稍后重试。",
    }
    code = err_no or 0
    base = f"讯飞语音转写失败（err_no={code}）：{failed}"
    hint = hints.get(code)
    return f"{base} —— {hint}" if hint else base


# 这几个错误说明「这条路走不通」，应该直接降级而不是重试
_LFASR_FATAL_CODES = {26601, 26625, 26633, 26607, 26623, 26622, 26631}


class LfasrUnavailable(RuntimeError):
    """语音转写不可用，调用方应降级到语音听写。"""

    def __init__(self, message: str, *, fatal: bool = True) -> None:
        super().__init__(message)
        self.fatal = fatal


def _post_form(client: httpx.Client, path: str, params: dict[str, Any]) -> dict[str, Any]:
    resp = client.post(path, data=params)
    resp.raise_for_status()
    return resp.json()


def transcribe_with_lfasr(
    audio_path: Path,
    credentials: LfasrCredentials,
    *,
    reporter: ProgressReporter,
    progress_range: tuple[int, int] = (5, 55),
) -> list[Utterance]:
    """走讯飞语音转写：prepare → upload → merge → getProgress → getResult。"""
    start, end = progress_range
    span = max(1, end - start)
    file_bytes = audio_path.read_bytes()
    file_len = len(file_bytes)
    slice_num = max(1, (file_len + LFASR_SLICE_BYTES - 1) // LFASR_SLICE_BYTES)

    logger.info(
        "语音转写开始：%s（%.1f MB，分 %d 片）· 凭据来源：%s",
        audio_path.name, file_len / 1024 / 1024, slice_num, credentials.source,
    )

    base = credentials.base_url or LFASR_BASE
    with httpx.Client(base_url=base, timeout=httpx.Timeout(120.0, connect=15.0)) as client:
        # ---- 1. prepare ----
        ts = str(int(time.time()))
        prepare_params = {
            "app_id": credentials.app_id,
            "signa": _signa(credentials.app_id, credentials.secret_key, ts),
            "ts": ts,
            "file_len": str(file_len),
            "file_name": audio_path.name,
            "slice_num": str(slice_num),
            "lfasr_type": "0",
            # 角色分离：has_seperate 打开，并声明是两个人对话
            "has_seperate": "true",
            "speaker_number": "2",
            "role_type": "1",
            # 顺滑词：官方就会过滤"嗯/啊"这类语气词（结果里标记为 wp=s）
            "has_smooth": "true",
            "eng_vad_margin": "1",
            # 科技领域，能明显改善技术名词识别
            "pd": "tech",
        }
        result = _post_form(client, "/prepare", prepare_params)
        if result.get("ok") != 0:
            code = result.get("err_no")
            message = _lfasr_error_text(code, result.get("failed") or "")
            raise LfasrUnavailable(message, fatal=code in _LFASR_FATAL_CODES)

        task_id = result.get("data")
        if not task_id:
            raise LfasrUnavailable("语音转写预处理没有返回 task_id", fatal=False)
        logger.info("语音转写任务已创建 task_id=%s", task_id)
        reporter.emit(start + int(span * 0.05), "已提交转写任务，正在上传音频")

        # ---- 2. upload（按 10M 切片，必须按顺序） ----
        slice_gen = _SliceIdGenerator()
        for idx in range(slice_num):
            chunk = file_bytes[idx * LFASR_SLICE_BYTES:(idx + 1) * LFASR_SLICE_BYTES]
            ts = str(int(time.time()))
            upload_params = {
                "app_id": credentials.app_id,
                "signa": _signa(credentials.app_id, credentials.secret_key, ts),
                "ts": ts,
                "task_id": task_id,
                "slice_id": slice_gen.next(),
            }
            resp = client.post(
                "/upload",
                data=upload_params,
                files={"content": (audio_path.name, chunk, "application/octet-stream")},
            )
            resp.raise_for_status()
            up = resp.json()
            if up.get("ok") != 0:
                raise LfasrUnavailable(
                    f"第 {idx + 1}/{slice_num} 片上传失败：{up.get('failed')}", fatal=False
                )
            ratio = 0.05 + 0.35 * (idx + 1) / slice_num
            reporter.emit(start + int(span * ratio),
                          f"正在上传音频 {idx + 1}/{slice_num} 片")
            logger.info("  第 %d/%d 片上传成功", idx + 1, slice_num)

        # ---- 3. merge ----
        ts = str(int(time.time()))
        merged = _post_form(client, "/merge", {
            "app_id": credentials.app_id,
            "signa": _signa(credentials.app_id, credentials.secret_key, ts),
            "ts": ts,
            "task_id": task_id,
        })
        if merged.get("ok") != 0:
            raise LfasrUnavailable(f"合并音频失败：{merged.get('failed')}", fatal=False)

        # ---- 4. 轮询进度 ----
        reporter.emit(start + int(span * 0.45), "音频已提交，等待转写结果")
        deadline = time.time() + LFASR_MAX_WAIT_SECONDS
        status = 0
        while time.time() < deadline:
            time.sleep(LFASR_POLL_SECONDS)
            ts = str(int(time.time()))
            prog = _post_form(client, "/getProgress", {
                "app_id": credentials.app_id,
                "signa": _signa(credentials.app_id, credentials.secret_key, ts),
                "ts": ts,
                "task_id": task_id,
            })
            if prog.get("ok") != 0:
                code = prog.get("err_no")
                if code in _LFASR_FATAL_CODES:
                    raise LfasrUnavailable(
                        _lfasr_error_text(code, prog.get("failed") or ""), fatal=True
                    )
                logger.warning("查询转写进度失败（继续重试）：%s", prog.get("failed"))
                continue

            payload = prog.get("data")
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except json.JSONDecodeError:
                    payload = {}
            payload = payload or {}
            status = int(payload.get("status", 0))
            desc = payload.get("desc", "")
            logger.info("语音转写进度：status=%s desc=%s", status, desc)
            ratio = 0.45 + 0.45 * min(status, LFASR_DONE_STATUS) / LFASR_DONE_STATUS
            reporter.emit(start + int(span * ratio), f"转写中：{desc or '处理中'}")
            if status == LFASR_DONE_STATUS:
                break
        else:
            raise LfasrUnavailable("语音转写超时（超过 1 小时仍未完成）", fatal=False)

        # ---- 5. 取结果 ----
        ts = str(int(time.time()))
        got = _post_form(client, "/getResult", {
            "app_id": credentials.app_id,
            "signa": _signa(credentials.app_id, credentials.secret_key, ts),
            "ts": ts,
            "task_id": task_id,
        })
        if got.get("ok") != 0:
            raise LfasrUnavailable(f"获取转写结果失败：{got.get('failed')}", fatal=False)

        data = got.get("data")
        if isinstance(data, str):
            data = json.loads(data)
        if not isinstance(data, list):
            raise LfasrUnavailable("转写结果格式异常", fatal=False)

    reporter.emit(end, "转写完成")
    return _lfasr_to_utterances(data)


def _lfasr_to_utterances(data: list[dict[str, Any]]) -> list[Utterance]:
    """
    把 LFASR 的句子列表转成 Utterance。

    结果字段：bg/ed 毫秒时间戳，onebest 句子内容，speaker 说话人编号（1 起，未开启分离时为 0）。
    """
    utterances: list[Utterance] = []
    for item in data:
        content = (item.get("onebest") or "").strip()
        if not content:
            continue
        try:
            speaker_id = int(item.get("speaker") or 0)
        except (TypeError, ValueError):
            speaker_id = 0
        utterances.append(Utterance(
            seq=len(utterances) + 1,
            text=content,
            start_ms=int(float(item.get("bg") or 0)),
            end_ms=int(float(item.get("ed") or 0)),
            speaker_id=speaker_id,
        ))
    logger.info(
        "语音转写结果：%d 句，说话人编号 %s",
        len(utterances), sorted({u.speaker_id for u in utterances}),
    )
    return utterances


def _credentials_for_provider(provider_id: int) -> LfasrCredentials | None:
    """按 provider id 精确取凭据（用户刚在界面上填完就点测试，用它）"""
    from app.services.asr import _row_to_credentials

    sql = text(
        "SELECT id, name, vendor, base_url, app_id, api_key_enc, api_secret_enc "
        "FROM bb_ai_provider WHERE id = :id"
    )
    with get_engine().connect() as conn:
        row = conn.execute(sql, {"id": provider_id}).fetchone()
    if row is None:
        return None
    cred = _row_to_credentials(row, source=f"AI 配置（{row[1]}）")
    if not (cred.app_id and cred.api_secret):
        return None
    return LfasrCredentials(
        app_id=cred.app_id,
        secret_key=cred.api_secret,
        source=cred.source,
        base_url=(row[3] or LFASR_BASE).rstrip("/") or LFASR_BASE,
    )


def probe_lfasr(provider_id: int | None = None) -> dict[str, Any]:
    """
    探测语音转写能不能用。

    只调 prepare，**不上传音频、不消耗转写时长**，所以可以放心点"测试"。
    这一步就能定死三件事：凭据对不对、服务开没开通、角色分离参数收不收。
    """
    started = time.time()
    creds: LfasrCredentials | None = None
    if provider_id:
        try:
            creds = _credentials_for_provider(int(provider_id))
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"读取凭据失败：{exc}", "hint": ""}
    if creds is None:
        creds = resolve_lfasr_credentials()
    if creds is None:
        return {
            "ok": False,
            "error": "没有找到可用的语音转写凭据",
            "hint": "先填好 APPID / APIKey / APISecret 并保存，再点测试",
        }

    ts = str(int(time.time()))
    params = {
        "app_id": creds.app_id,
        "signa": _signa(creds.app_id, creds.secret_key, ts),
        "ts": ts,
        "file_len": "1048576",
        "file_name": "probe.mp3",
        "slice_num": "1",
        "lfasr_type": "0",
        "has_seperate": "true",
        "speaker_number": "2",
        "role_type": "1",
    }
    try:
        with httpx.Client(
            base_url=creds.base_url or LFASR_BASE,
            timeout=httpx.Timeout(30.0, connect=10.0),
        ) as client:
            result = _post_form(client, "/prepare", params)
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": f"请求讯飞失败：{type(exc).__name__}: {exc}",
            "hint": "检查网络，并确认 Base URL 是 https://raasr.xfyun.cn/api",
            "endpoint": creds.base_url,
        }

    latency = int((time.time() - started) * 1000)
    if result.get("ok") == 0:
        logger.info("语音转写探测通过（%d ms，来源 %s）", latency, creds.source)
        return {
            "ok": True,
            "latencyMs": latency,
            "endpoint": creds.base_url,
            "source": creds.source,
            "message": f"语音转写可用，已开启角色分离（凭据来源：{creds.source}）",
        }

    code = result.get("err_no")
    logger.warning("语音转写探测失败 err_no=%s failed=%s", code, result.get("failed"))
    return {
        "ok": False,
        "error": _lfasr_error_text(code, result.get("failed") or ""),
        "hint": ("到讯飞控制台【语音转写】页面领取免费额度；"
                 "并确认该服务的 APISecret 与语音听写不是同一个（讯飞每个服务密钥独立）"),
        "endpoint": creds.base_url,
        "errNo": code,
    }


# ---------------------------------------------------------------------------
#  主路径：极速录音转写大模型（ost）
# ---------------------------------------------------------------------------
#
# ⚠️ 这跟下面的 lfasr（raasr.xfyun.cn）是**两个完全不同的服务**，别混：
#
#                极速录音转写（本段）              语音转写（lfasr，下面那段）
#   上传         upload-ost-api.xfyun.cn/file/...  raasr.xfyun.cn/api/upload
#   建任务       ost-api.xfyun.cn/v2/ost/pro_create raasr.xfyun.cn/api/prepare
#   查询         ost-api.xfyun.cn/v2/ost/query      raasr.xfyun.cn/api/getResult
#   鉴权         HMAC-SHA256 + digest 头            base64(HmacSHA1(MD5(appid+ts)))
#   角色分离     business.vspp_on = 1               has_seperate = true
#   速度         1 小时音频约 1 分钟                明显更慢
#
# 为什么优先用它：**快**。之前降级路径（语音听写）必须按 1 倍速发送音频，
# 30 分钟录音光发送就要 30 分钟，还因为 eos 判定问题大量失败。
# 极速转写是服务端异步处理，同一份录音几分钟就出结果，且自带角色分离。
#
# 一个关键限制（踩过才知道）：
#   **官方明确「目前 mp3 不支持角色分离」**。
#   而用户的录音经常是 .mp3 扩展名、实际 AAC 封装 —— 直接传上去拿不到 spk 字段。
#   所以这里统一先转成 **16k 单声道 raw PCM** 再上传（PCM 支持角色分离）。

OST_UPLOAD_HOST = "upload-ost-api.xfyun.cn"
OST_API_HOST = "ost-api.xfyun.cn"
OST_UPLOAD_SMALL_PATH = "/file/upload"
OST_MPU_INIT_PATH = "/file/mpupload/init"
OST_MPU_UPLOAD_PATH = "/file/mpupload/upload"
OST_MPU_COMPLETE_PATH = "/file/mpupload/complete"
OST_CREATE_PATH = "/v2/ost/pro_create"
OST_QUERY_PATH = "/v2/ost/query"

OST_SMALL_UPLOAD_LIMIT = 30 * 1024 * 1024   # 官方：<30M 走小文件上传，否则分块
OST_SLICE_BYTES = 10 * 1024 * 1024          # 分块大小，跟官方 demo 一个量级
# 直传单片上限。留出余量（官方阈值 30M），避免边界上被服务端拒。
# 28MB / 32KB每秒 ≈ 15 分钟音频一片。
OST_PIECE_BYTES = 28 * 1024 * 1024
OST_POLL_SECONDS = 5
OST_MAX_WAIT_SECONDS = 40 * 60
OST_DONE_STATUS = {"3", "4"}                # 3 处理完成  4 回调完成

# 最近一次极速转写的分片数。
# 为什么要有这个全局：分片上传时**每片的说话人编号是独立分配的**，
# 第 2 片里引擎可能把面试官编成 0，直接拼起来会把两个人的话搞反。
# 调用方据此决定是否让大模型重新统一角色。
_LAST_OST_PIECES = 0


@dataclass
class OstCredentials:
    app_id: str
    api_key: str
    api_secret: str
    source: str
    provider_id: int = 0
    base_url: str = "https://ost-api.xfyun.cn/v2/ost"


class OstUnavailable(RuntimeError):
    """极速录音转写不可用。fatal=False 表示"没配置/可降级"，不必报错给用户。"""

    def __init__(self, message: str, *, fatal: bool = True) -> None:
        super().__init__(message)
        self.fatal = fatal


def _ost_error_text(err_no: Any, message: str) -> str:
    """把讯飞返回的错误码翻译成"下一步该干什么"。"""
    try:
        code = int(err_no)
    except (TypeError, ValueError):
        code = -1
    table = {
        10107: "音频编码字段不对（encoding 传值不规范）。",
        10303: "参数值不规范，检查 request_id / app_id 等是否为空。",
        10043: "音频解码失败：上传的音频和 encoding 声明不一致。",
        20304: "静音音频或格式不符：需要 16k、16bit、单声道。",
        11203: "该服务的并发/额度用完了，稍后重试。",
    }
    hint = table.get(code)
    if code in (401, 403) or "signature" in (message or "").lower():
        hint = ("鉴权失败：极速录音转写的 APIKey/APISecret 与语音听写**不是同一套**，"
                "请到讯飞控制台该服务的页面单独获取。")
    return f"{message}（{hint}）" if hint else (message or "未知错误")


def resolve_ost_credentials() -> OstCredentials | None:
    """
    找【极速录音转写】的凭据。

    讯飞每个服务的密钥是独立的，所以只认明确指向这个服务的配置：
      vendor = xfyun_ost，或 base_url 里含 ost-api。
    找不到就返回 None（调用方自动降级到 lfasr / 语音听写）。
    """
    sql = text(
        "SELECT id, name, vendor, base_url, app_id, api_key_enc, api_secret_enc "
        "FROM bb_ai_provider "
        "WHERE capability LIKE '%ASR%' AND enabled = 1 "
        "ORDER BY priority ASC, id ASC"
    )
    try:
        with get_engine().connect() as conn:
            rows = conn.execute(sql).fetchall()
    except Exception as exc:  # noqa: BLE001
        logger.warning("查询极速转写凭据失败：%s", exc)
        return None

    from app.services.asr import _row_to_credentials  # 复用同一套解密逻辑

    # ⚠️ 列顺序陷阱：这里的查询是
    #      (id, name, vendor, base_url, app_id, api_key_enc, api_secret_enc)
    #    而 _row_to_credentials 期望的是
    #      (name, app_id, key_enc, secret_enc, base_url)
    #    必须重排，否则会把「厂商名」当 app_id、「base_url」当密钥发出去，
    #    服务端只会回一句 26601 非法应用信息|no appId info，
    #    看着像"服务没开通"，实际是自己拼错了 —— 这个坑踩过一次，注释留证。
    def _reorder(row: Any) -> tuple[Any, ...]:
        return (row[1], row[4], row[5], row[6], row[3])

    dedicated: list[Any] = []
    fallback: list[Any] = []
    for row in rows:
        vendor = (row[2] or "").lower()
        base_url = (row[3] or "").lower()
        if vendor == "xfyun_ost" or "ost-api" in base_url:
            dedicated.append(row)
        elif vendor == "xfyun":
            fallback.append(row)

    # 优先用专门配的那条；没有再复用「语音听写」那条。
    # 实测：极速录音转写与语音听写**共用同一套 APPID/APIKey/APISecret**
    #（同一应用下开通即可），所以用户不用重复填一遍 —— 这是能自动跑通的关键。
    for ordered, is_dedicated in ((dedicated, True), (fallback, False)):
        for row in ordered:
            try:
                cred = _row_to_credentials(_reorder(row), source=f"AI 配置（{row[1]}）")
            except Exception as exc:  # noqa: BLE001
                logger.warning("解密极速转写凭据失败 provider=%s：%s", row[0], exc)
                continue
            if cred.app_id and cred.api_key and cred.api_secret:
                suffix = "" if is_dedicated else "（复用语音听写凭据）"
                return OstCredentials(
                    app_id=cred.app_id,
                    api_key=cred.api_key,
                    api_secret=cred.api_secret,
                    source=cred.source + suffix,
                    provider_id=int(row[0]),
                )
            logger.warning("极速转写凭据不完整（provider #%s），跳过", row[0])
    return None


def _ost_auth_headers(host: str, path: str, method: str, body: bytes,
                      cred: OstCredentials, *, with_digest: bool = True) -> dict[str, str]:
    """
    构造鉴权头。

    signature_origin 的格式是固定的（注意 ':' 后面有一个空格）：
        host: xxx
        date: xxx
        POST /path HTTP/1.1
        digest: SHA-256=xxx

    ⚠️ 文档示例里 headers 含 digest，但部分讯飞 HTTP 接口不带。
    所以留了 with_digest 开关：先按文档带 digest，鉴权失败再退回不带。
    """
    import email.utils
    import uuid  # noqa: F401  （占位，避免误用）

    date = email.utils.formatdate(usegmt=True)
    request_line = f"{method} {path} HTTP/1.1"

    headers = {"host": host, "date": date}
    if with_digest:
        digest = "SHA-256=" + base64.b64encode(hashlib.sha256(body).digest()).decode()
        headers["digest"] = digest
        origin = f"host: {host}\ndate: {date}\n{request_line}\ndigest: {digest}"
        signed = "host date request-line digest"
    else:
        origin = f"host: {host}\ndate: {date}\n{request_line}"
        signed = "host date request-line"

    signature = base64.b64encode(
        hmac.new(cred.api_secret.encode("utf-8"), origin.encode("utf-8"), hashlib.sha256).digest()
    ).decode()
    headers["authorization"] = (
        f'api_key="{cred.api_key}", algorithm="hmac-sha256", '
        f'headers="{signed}", signature="{signature}"'
    )
    return headers


def _ost_post(client: httpx.Client, host: str, path: str, body: bytes,
              cred: OstCredentials, content_type: str) -> dict[str, Any]:
    """POST 到 ost 接口，鉴权失败时自动退回"不带 digest"的签名再试一次。"""
    last: Exception | None = None
    for with_digest in (True, False):
        headers = _ost_auth_headers(host, path, "POST", body, cred, with_digest=with_digest)
        headers["content-type"] = content_type
        try:
            resp = client.post(f"https://{host}{path}", content=body, headers=headers, timeout=120.0)
        except Exception as exc:  # noqa: BLE001
            last = exc
            continue
        if resp.status_code in (401, 403):
            last = OstUnavailable(
                f"极速录音转写鉴权失败（HTTP {resp.status_code}）：{resp.text[:200]}"
            )
            logger.warning("极速转写鉴权失败（with_digest=%s），换另一种签名重试", with_digest)
            continue
        try:
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            last = OstUnavailable(f"极速转写返回非 JSON（HTTP {resp.status_code}）：{resp.text[:200]}")
            continue
        if data.get("code") not in (0, "0", None):
            raise OstUnavailable(
                f"极速转写接口返回错误 code={data.get('code')}："
                f"{_ost_error_text(data.get('code'), str(data.get('message') or ''))}"
            )
        return data
    raise last if isinstance(last, OstUnavailable) else OstUnavailable(f"极速转写请求失败：{last}")


def _ost_multipart(parts: list[dict[str, Any]]) -> tuple[str, bytes]:
    """
    手工拼 multipart 请求体。

    为什么要手工拼：**鉴权的 digest 是对整个 body 算 SHA-256**，
    但用 httpx 的 files= 时 body 是库内部生成的，拿不到字节就没法算摘要。
    """
    import io
    import uuid

    boundary = "----beibeiost" + uuid.uuid4().hex
    out = io.BytesIO()
    for part in parts:
        out.write(f"--{boundary}\r\n".encode())
        if part.get("filename"):
            out.write(
                f'Content-Disposition: form-data; name="{part["name"]}"; '
                f'filename="{part["filename"]}"\r\n'.encode()
            )
            out.write(f'Content-Type: {part.get("content_type", "application/octet-stream")}\r\n\r\n'.encode())
            out.write(part["data"])
            out.write(b"\r\n")
        else:
            out.write(f'Content-Disposition: form-data; name="{part["name"]}"\r\n\r\n'.encode())
            out.write(str(part["value"]).encode("utf-8"))
            out.write(b"\r\n")
    out.write(f"--{boundary}--\r\n".encode())
    return boundary, out.getvalue()


def _ost_upload_small(pcm: bytes, request_id: str, cred: OstCredentials,
                      client: httpx.Client) -> str:
    """小文件（<30M）一次传完，返回可下载的 url。"""
    boundary, body = _ost_multipart([
        {"name": "data", "filename": "audio.pcm", "content_type": "application/octet-stream", "data": pcm},
        {"name": "app_id", "value": cred.app_id},
        {"name": "request_id", "value": request_id},
    ])
    data = _ost_post(client, OST_UPLOAD_HOST, OST_UPLOAD_SMALL_PATH, body, cred,
                     f"multipart/form-data; boundary={boundary}")
    url = ((data.get("data") or {}).get("url")) or ""
    if not url:
        raise OstUnavailable(f"极速转写上传未返回 url：{data}")
    return url


def _ost_upload_multipart(pcm: bytes, request_id: str, cred: OstCredentials,
                          client: httpx.Client, reporter: ProgressReporter,
                          progress_range: tuple[int, int]) -> str:
    """
    大文件分块上传：init → 逐块 upload → complete。

    30 分钟录音的 16k 单声道 PCM 有 57MB，超过 30M 阈值，必须走这条路。
    """
    import json as _json

    lo, hi = progress_range

    # 1) 初始化
    init_body = _json.dumps({"request_id": request_id, "app_id": cred.app_id}).encode()
    data = _ost_post(client, OST_UPLOAD_HOST, OST_MPU_INIT_PATH, init_body, cred, "application/json")
    upload_id = ((data.get("data") or {}).get("upload_id")) or ""
    if not upload_id:
        raise OstUnavailable(f"极速转写分块上传初始化失败：{data}")

    # 2) 逐块上传
    total = max(1, (len(pcm) + OST_SLICE_BYTES - 1) // OST_SLICE_BYTES)
    for index in range(total):
        piece = pcm[index * OST_SLICE_BYTES:(index + 1) * OST_SLICE_BYTES]
        boundary, body = _ost_multipart([
            {"name": "data", "filename": f"slice{index}.pcm",
             "content_type": "application/octet-stream", "data": piece},
            {"name": "app_id", "value": cred.app_id},
            {"name": "request_id", "value": request_id},
            {"name": "upload_id", "value": upload_id},
            {"name": "slice_id", "value": index},
        ])
        _ost_post(client, OST_UPLOAD_HOST, OST_MPU_UPLOAD_PATH, body, cred,
                  f"multipart/form-data; boundary={boundary}")
        reporter.emit(lo + int((hi - lo) * (index + 1) / total / 2),
                      f"上传音频 {index + 1}/{total} 片")

    # 3) 完成
    done_body = _json.dumps({"request_id": request_id, "app_id": cred.app_id,
                             "upload_id": upload_id}).encode()
    data = _ost_post(client, OST_UPLOAD_HOST, OST_MPU_COMPLETE_PATH, done_body, cred, "application/json")
    url = ((data.get("data") or {}).get("url")) or ""
    if not url:
        raise OstUnavailable(f"极速转写分块上传完成但没返回 url：{data}")
    return url


def _ost_to_utterances(result: dict[str, Any]) -> list[Utterance]:
    """
    解析转写结果。

    lattice 里的每一项是一段话，带 `spk`（"段落-0" 这种，数字就是说话人编号）
    和 `json_1best.st.rt[].ws[].cw[].w`（逐词）。优先用后处理过的 lattice，
    没有再用 lattice2（原始结果）。
    """
    lattice = result.get("lattice") or result.get("lattice2") or []
    out: list[Utterance] = []
    seq = 0
    for item in lattice:
        if not isinstance(item, dict):
            continue
        st = ((item.get("json_1best") or {}).get("st") or {})
        words: list[str] = []
        for rt in (st.get("rt") or []):
            for ws in (rt.get("ws") or []):
                for cw in (ws.get("cw") or []):
                    word = cw.get("w")
                    if word:
                        words.append(str(word))
        text = "".join(words).strip()
        if not text:
            continue
        speaker_id = 0
        match = re.search(r"(\d+)", str(item.get("spk") or ""))
        if match:
            speaker_id = int(match.group(1)) + 1     # 引擎从 0 开始，这里从 1 开始
        seq += 1
        out.append(Utterance(
            seq=seq,
            text=text,
            start_ms=int(item.get("begin") or 0),
            end_ms=int(item.get("end") or 0),
            speaker_id=speaker_id,
        ))
    return out


def transcribe_with_ost(
    audio_path: Path,
    *,
    reporter: ProgressReporter,
    progress_range: tuple[int, int] = (5, 55),
    speaker_num: int = 2,
    credentials: OstCredentials | None = None,
) -> list[Utterance]:
    """
    极速录音转写主路径：转码 16k 单声道 PCM → 上传 → 建任务 → 轮询 → 解析。

    speaker_num=2 是「面试官 + 我」，正好对应讯飞的"指定说话人个数"。
    传 0 表示盲分（引擎自己判断几个人）。
    """
    import json as _json
    import uuid

    start, end = progress_range
    span = max(1, end - start)

    cred = credentials or resolve_ost_credentials()
    if cred is None:
        raise OstUnavailable(
            "没有找到「极速录音转写」的凭据。到「AI 配置」新增一条 ASR 能力、"
            "厂商选「极速录音转写大模型（角色分离）」的配置即可启用。",
            fatal=False,
        )

    from app.services.asr import transcode_to_pcm16k

    reporter.emit(start, "正在转换音频（极速转写需要 16k 单声道 PCM）")
    audio_bytes = audio_path.read_bytes()

    def work() -> list[Utterance]:
        pcm = transcode_to_pcm16k(audio_bytes, suffix=audio_path.suffix or ".mp3")
        duration_s = int(len(pcm) / 2 / 16000)
        if duration_s < 5:
            raise OstUnavailable("音频太短（不足 5 秒），极速转写对这个长度不划算。", fatal=False)
        logger.info("极速转写：音频 %.1f 秒，PCM %.1f MB，凭据来源 %s",
                    duration_s, len(pcm) / 1024 / 1024, cred.source)

        # ---- 分片：绕开官方的分块上传接口 ----
        #
        # 文档给了 /file/mpupload/* 三件套（init → upload → complete）做分块上传，
        # 但**实测调用直接报**：
        #     code=10001: silceId must not be empty
        # 即使按文档把 slice_id 作为表单字段传了，服务端仍认不出来
        #（文档示例与实际实现有出入，且错误信息里的 silceId 拼写也说明是服务端自研字段）。
        #
        # 而 /file/upload 这条小文件直传是**实测可用**的（探测就是走它成功的，能建出任务）。
        # 所以改成：把 PCM 按 28MB 切成若干片，每片各走一次直传、各建一个任务，
        # 最后按时间偏移合并 —— 复用已验证接口，不再赌那个有问题的分块上传。
        #
        # 代价：每片的说话人编号是**相互独立**的（第 2 片里引擎可能把面试官编成 0）。
        # 所以多片时必须让大模型统一角色，见调用方的 role_source 处理。
        pieces = [pcm[i:i + OST_PIECE_BYTES] for i in range(0, len(pcm), OST_PIECE_BYTES)]
        global _LAST_OST_PIECES
        _LAST_OST_PIECES = len(pieces)
        logger.info("极速转写：PCM %.1f MB，切成 %d 片直传（单片上限 %d MB）",
                    len(pcm) / 1024 / 1024, len(pieces), OST_PIECE_BYTES // 1024 // 1024)

        merged: list[Utterance] = []
        with httpx.Client(timeout=httpx.Timeout(180.0, connect=20.0)) as client:
            # 1) 逐片上传 + 建任务，记下每片在整段录音里的起始偏移
            #
            # ⚠️ pending 里必须**一并存下片号**。踩过的坑：轮询阶段如果直接用上传循环的
            #    变量 index，拿到的是循环结束后的残留值（永远等于最后一片），
            #    结果所有片的说话人编号前缀相同、相互撞车，角色判定就错了。
            pending: dict[str, tuple[int, int]] = {}   # task_id -> (起始毫秒, 片号)
            offset_ms = 0
            for index, piece in enumerate(pieces):
                piece_ms = int(len(piece) / 2 / 16000 * 1000)
                rid = uuid.uuid4().hex[:32]
                reporter.emit(
                    start + int(span * 0.3 * (index + 1) / len(pieces)),
                    f"上传音频 {index + 1}/{len(pieces)} 片" + ("（整段一次上传）" if len(pieces) == 1 else ""),
                )
                audio_url = _ost_upload_small(piece, rid, cred, client)
                payload = {
                    "common": {"app_id": cred.app_id},
                    "business": {
                        "request_id": rid,
                        "language": "zh_cn",
                        "domain": "pro_ost_ed",
                        "accent": "mandarin",
                        "duration": int(piece_ms / 1000),
                        "vspp_on": 1 if speaker_num else 0,   # 说话人分离
                        "speaker_num": speaker_num or 0,
                        "language_type": 1,                   # 中英混合自动
                        "postproc_on": 1,
                    },
                    "data": {
                        "audio_url": audio_url,
                        "audio_src": "http",
                        "audio_size": len(piece),
                        "format": "audio/L16;rate=16000",
                        "encoding": "raw",                    # 传的是 raw PCM
                    },
                }
                body = _json.dumps(payload, ensure_ascii=False).encode("utf-8")
                data = _ost_post(client, OST_API_HOST, OST_CREATE_PATH, body, cred, "application/json")
                task_id = str(((data.get("data") or {}).get("task_id")) or "")
                if not task_id:
                    raise OstUnavailable(f"极速转写创建任务失败（第 {index + 1} 片）：{data}")
                pending[task_id] = (offset_ms, index)
                offset_ms += piece_ms
                logger.info("极速转写：第 %d/%d 片任务 %s 已创建", index + 1, len(pieces), task_id)

            # 2) 轮询所有片，谁先好就先收谁
            waited = 0
            while pending and waited < OST_MAX_WAIT_SECONDS:
                time.sleep(OST_POLL_SECONDS)
                waited += OST_POLL_SECONDS
                for task_id in list(pending):
                    base, piece_index = pending[task_id]
                    qbody = _json.dumps({
                        "common": {"app_id": cred.app_id},
                        "business": {"task_id": task_id},
                    }).encode("utf-8")
                    q = _ost_post(client, OST_API_HOST, OST_QUERY_PATH, qbody, cred, "application/json")
                    qd = q.get("data") or {}
                    status = str(qd.get("task_status") or "")
                    if status in OST_DONE_STATUS:
                        part = _ost_to_utterances(qd.get("result") or {})
                        for item in part:
                            merged.append(Utterance(
                                seq=0,
                                text=item.text,
                                start_ms=item.start_ms + base,
                                end_ms=item.end_ms + base,
                                # 说话人编号做「片隔离」：片号*100 + 片内编号。
                                # 否则两片的编号会撞在一起（都从 1 开始），
                                # 合并后就分不清"第 1 片的说话人 1"和"第 2 片的说话人 1"了。
                                speaker_id=piece_index * 100 + (item.speaker_id or 1),
                            ))
                        del pending[task_id]
                        logger.info("极速转写：片任务 %s 完成（%d 段，偏移 %d ms）",
                                    task_id, len(part), base)
                    elif status in ("-1", "-2"):
                        del pending[task_id]
                        logger.warning("极速转写：片任务 %s 失败，状态 %s", task_id, status)
                reporter.emit(
                    start + int(span * 0.3) + min(int(span * 0.6), waited * 2),
                    f"转写中…（还剩 {len(pending)} 片，已等 {waited} 秒；1 小时音频约需 1 分钟）",
                )

        if not merged:
            raise OstUnavailable("极速转写没有返回任何内容。")
        merged.sort(key=lambda u: u.start_ms)
        for index, item in enumerate(merged, 1):
            item.seq = index
        logger.info("极速转写完成：%d 片 → %d 段", len(pieces), len(merged))
        return merged

    result = work()
    reporter.emit(end, f"转写完成，共 {len(result)} 段")
    return result


def probe_ost(credentials: OstCredentials | None = None) -> dict[str, Any]:
    """
    探测极速录音转写是否真的可用。

    ⚠️ 只测「上传」是不够的：上传接口基本不校验服务权限，随便一对密钥都能传成功，
    结果就是"探测通过、真跑任务时报错"。所以这里**真的建一次任务**，
    然后按返回错误码判断：

      code=0            → 完全可用
      20304 / 10043     → 音频被拒（1 秒静音太短），但**鉴权和服务权限都没问题** ✅
      26601 / 26625 …   → 服务没开通或应用信息不对 ❌
      401 / 403         → 密钥不对 ❌

    这样即使拿一小段静音去试，也能区分"服务没开通"和"音频不合格"。
    """
    import json as _json
    import uuid

    cred = credentials or resolve_ost_credentials()
    if cred is None:
        return {
            "ok": False,
            "message": ("没有找到「极速录音转写」的凭据。到「AI 配置」新增一条 ASR 能力、"
                        "厂商选「极速录音转写大模型（角色分离）」，"
                        "填入该服务自己的 APPID / APIKey / APISecret。"),
            "endpoint": f"https://{OST_API_HOST}{OST_CREATE_PATH}",
        }

    import numpy as np

    silence = np.zeros(16000, dtype="<i2").tobytes()   # 1 秒静音，够触发上传与建任务
    request_id = uuid.uuid4().hex[:32]
    endpoint = f"https://{OST_API_HOST}{OST_CREATE_PATH}"

    try:
        with httpx.Client(timeout=httpx.Timeout(90.0, connect=15.0)) as client:
            audio_url = _ost_upload_small(silence, request_id, cred, client)
            payload = {
                "common": {"app_id": cred.app_id},
                "business": {
                    "request_id": request_id,
                    "language": "zh_cn",
                    "domain": "pro_ost_ed",
                    "accent": "mandarin",
                    "duration": 1,
                    "vspp_on": 0,      # 探测阶段不要求角色分离，避免音频不合格干扰判断
                    "speaker_num": 0,
                },
                "data": {
                    "audio_url": audio_url,
                    "audio_src": "http",
                    "audio_size": len(silence),
                    "format": "audio/L16;rate=16000",
                    "encoding": "raw",
                },
            }
            body = _json.dumps(payload, ensure_ascii=False).encode("utf-8")
            try:
                data = _ost_post(client, OST_API_HOST, OST_CREATE_PATH, body, cred, "application/json")
            except OstUnavailable as exc:
                msg = str(exc)
                # 音频不合格 ≠ 服务不可用：这恰恰证明鉴权和服务权限都通过了
                if "20304" in msg or "10043" in msg or "静音" in msg:
                    return {
                        "ok": True,
                        "message": (f"极速录音转写可用（凭据来源：{cred.source}）。"
                                    "探测音频是 1 秒静音，服务端按预期拒绝了它 —— "
                                    "这正好说明鉴权与服务权限都正常。"),
                        "endpoint": endpoint,
                    }
                return {"ok": False, "message": msg, "endpoint": endpoint}
        return {
            "ok": True,
            "message": f"极速录音转写可用（凭据来源：{cred.source}）",
            "endpoint": endpoint,
        }
    except OstUnavailable as exc:
        return {"ok": False, "message": str(exc), "endpoint": endpoint}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": f"{type(exc).__name__}: {exc}", "endpoint": endpoint}


# ---------------------------------------------------------------------------
#  降级：语音听写 iat
# ---------------------------------------------------------------------------

_SENT_SPLIT_RE = re.compile(r"(?<=[。！？；!?;])\s*")
"""仅用于诊断/兜底展示。**不要**拿它切说话人边界 —— 见 transcribe_with_iat 的说明。"""


def transcribe_with_iat(
    audio_path: Path,
    *,
    reporter: ProgressReporter,
    progress_range: tuple[int, int] = (5, 55),
    concurrency: int = 0,
) -> list[Utterance]:
    """
    降级路径：用已配置的【语音听写】按 35 秒切段转写。

    这条路**拿不到说话人信息**，所以每段再按标点切成句子，
    时间戳按字符数在段内均摊 —— 只用于展示顺序，不承诺精确。
    """
    start, end = progress_range
    span = max(1, end - start)
    reporter.emit(start, "正在转码音频（语音听写降级模式）")

    audio_bytes = audio_path.read_bytes()
    pcm = transcode_to_pcm16k(audio_bytes, suffix=audio_path.suffix or ".mp3")
    duration_ms = int(len(pcm) / 2 / IAT_SAMPLE_RATE * 1000)
    segments = _split_pcm(pcm)
    logger.info(
        "语音听写降级：音频 %.1f 秒，切成 %d 段",
        duration_ms / 1000, len(segments),
    )

    credentials = resolve_xfyun_credentials()

    if concurrency <= 0:
        concurrency = get_settings().iat_concurrency

    async def run_all() -> tuple[list[str], int, int]:
        """
        逐段识别。返回 (文本列表, 跳过数, 失败数)。

        ⚠️ 两处关键容错，都是踩过坑才加的：

        1. **静音段直接跳过，不发给讯飞。**
           实测：录音开头常有几十秒到几分钟的空档（按下录音键才开口）。
           静音段发过去，讯飞服务端收不到语音信号，会按 `server read msg timeout`
           断开连接 —— 而且**每段要耗 57 秒 × 3 次重试**。
           30 分钟的录音里只要第 1 段是静音，整个任务就死在这里，
           一个字的转写都拿不到。永远不要指望静音段能识别出东西。

        2. **单段失败不再中断整场。**
           52 段里有一段网络抖动就丢整场，代价太大。改成跳过并计数，
        3. **并发分片**：讯飞听写是流式接口，音频必须按 1 倍速发送，
           所以单段耗时 ≈ 音频时长。串行跑 52 段 = 30 分钟，用户等到崩溃。
           改成 N 路并发后总耗时降到 ⌈段数/N⌉ × 单段时长 ——
           48 段、并发 6，约 5 分钟，**且不需要任何新服务**。
        """
        out: list[str] = [""] * len(segments)
        skipped = 0
        failed = 0
        done = 0
        lock = asyncio.Lock()
        sem = asyncio.Semaphore(max(1, concurrency))

        async def one(index: int, seg: bytes) -> None:
            nonlocal skipped, failed, done
            rms, _peak = _audio_level(seg)
            if rms < SILENCE_RMS:
                async with lock:
                    skipped += 1
                    done += 1
                    logger.info("  第 %d/%d 段是静音（RMS=%.1f），跳过不送识别",
                                index + 1, len(segments), rms)
                    self_done = done
                reporter.emit(
                    start + int(span * self_done / len(segments)),
                    f"语音识别中 {self_done}/{len(segments)} 段"
                    + (f"（跳过静音 {skipped}）" if skipped else ""),
                )
                return

            async with sem:
                try:
                    text = await _transcribe_segment(seg, credentials)
                    async with lock:
                        out[index] = text
                except AsrUnavailable as exc:
                    async with lock:
                        failed += 1
                        logger.warning("  第 %d/%d 段识别失败，跳过继续：%s",
                                       index + 1, len(segments), str(exc)[:200])
            async with lock:
                done += 1
                self_done = done
            reporter.emit(
                start + int(span * self_done / len(segments)),
                f"语音识别中 {self_done}/{len(segments)} 段"
                + (f"（跳过静音 {skipped}）" if skipped else ""),
            )

        await asyncio.gather(*(one(i, s) for i, s in enumerate(segments)))
        return out, skipped, failed

    try:
        texts, skipped, failed = asyncio.run(run_all())
    except AsrUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AsrUnavailable(f"语音听写失败：{exc}") from exc

    usable = sum(1 for t in texts if t.strip())
    logger.info(
        "语音听写降级完成：%d 段中 %d 段有内容，跳过静音 %d 段，识别失败 %d 段",
        len(segments), usable, skipped, failed,
    )
    if usable == 0:
        raise AsrUnavailable(
            "整段录音没有识别出任何文字。"
            + (f"其中 {skipped} 段是静音（几乎没有声音）—— 请确认录音时麦克风是否正常工作；"
               if skipped else "")
            + (f"{failed} 段识别失败（网络或讯飞服务问题）。" if failed else "")
        )

    # 预先算好每段的起止时间（段长不等，不能拿第 0 段去乘）
    offsets: list[tuple[int, int]] = []
    cursor_ms = 0
    for seg in segments:
        seg_ms = int(len(seg) / 2 / IAT_SAMPLE_RATE * 1000)
        offsets.append((cursor_ms, cursor_ms + seg_ms))
        cursor_ms += seg_ms

    # ⚠️ 这里刻意**不按标点切句**，一段就是一块。
    #
    # 原因：讯飞语音听写的标点恢复并不可靠，实测会把两个人的话连成一条逗号长串：
    #   「你好，请先做一个自我介绍面试官好，我叫张三，有三年 Java 后端经验……」
    # 第一句是面试官提问、第二句是候选人回答，但中间只有逗号甚至什么都没有。
    # 按标点切句会得到"一句话里两个人的内容"，后面再怎么判角色都救不回来。
    #
    # 所以改成：这里只保证"块"和音频时间范围对齐，真正的切句交给大模型
    # （见 infer_and_segment_by_llm），它能同时利用语义和上下文判断换人边界。
    blocks: list[Utterance] = []
    for index, chunk_text in enumerate(texts):
        chunk_text = (chunk_text or "").strip()
        if not chunk_text:
            continue
        seg_start, seg_end = offsets[index] if index < len(offsets) else (cursor_ms, cursor_ms)
        blocks.append(Utterance(
            seq=len(blocks) + 1,
            text=chunk_text,
            start_ms=seg_start,
            end_ms=seg_end,
            speaker_id=0,
        ))

    logger.info("语音听写降级结果：%d 块（无说话人信息，稍后由大模型切句）", len(blocks))
    return blocks


def _audio_duration_ms(audio_path: Path) -> int:
    """用 ffmpeg 转码顺带拿到时长；失败不影响主流程。"""
    try:
        audio_bytes = audio_path.read_bytes()
        pcm = transcode_to_pcm16k(audio_bytes, suffix=audio_path.suffix or ".mp3")
        return int(len(pcm) / 2 / IAT_SAMPLE_RATE * 1000)
    except Exception as exc:  # noqa: BLE001
        logger.warning("获取音频时长失败：%s", exc)
        return 0


# ---------------------------------------------------------------------------
#  大模型步骤
# ---------------------------------------------------------------------------

_ROLE_NAMES = {ROLE_INTERVIEWER: "面试官", ROLE_ME: "我"}


def _normalize_role(value: Any) -> int:
    try:
        role = int(value)
    except (TypeError, ValueError):
        return 0
    return role if role in (ROLE_INTERVIEWER, ROLE_ME) else 0


def _chunked(items: list[Any], size: int) -> list[list[Any]]:
    return [items[i:i + size] for i in range(0, len(items), size)]


def _chat_json(prompt: str, *, biz_id: int, task_type: str) -> dict[str, Any]:
    data, _ = llm_client.chat_json(
        [{"role": "user", "content": prompt}],
        task_type=task_type,
        biz_type="INTERVIEW_NOTE",
        biz_id=biz_id,
        temperature=0.2,
    )
    return data if isinstance(data, dict) else {}


def map_speakers_by_llm(
    utterances: list[Utterance], *, note_id: int, reporter: ProgressReporter
) -> dict[int, int]:
    """
    LFASR 给出了 speaker 编号，但编号本身没有语义（不知道 1 是谁）。
    取每个编号的若干代表性发言，让大模型判断哪个编号是面试官。
    """
    reporter.emit(60, "正在判断哪位是面试官")
    by_speaker: dict[int, list[str]] = {}
    for item in utterances:
        by_speaker.setdefault(item.speaker_id, []).append(item.text)

    if len(by_speaker) <= 1:
        only = next(iter(by_speaker), 0)
        logger.info("只识别出 1 个说话人（编号 %s），无法区分角色", only)
        return {only: ROLE_ME}

    # 每个说话人取开头、中间、结尾各一段，避免只看开头误判
    lines: list[str] = []
    for speaker_id, texts in sorted(by_speaker.items()):
        picks = [texts[0]]
        if len(texts) > 2:
            picks.append(texts[len(texts) // 2])
        if len(texts) > 1:
            picks.append(texts[-1])
        for sample in picks:
            lines.append(f"[说话人{speaker_id}] {sample[:200]}")
    prompt = prompt_service.render(
        "INTERVIEW_NOTE_SPEAKER_MAP",
        speaker_samples="\n".join(lines[:40]),
        speaker_ids=",".join(str(s) for s in sorted(by_speaker)),
    )
    try:
        data = _chat_json(prompt, biz_id=note_id, task_type="INTERVIEW_NOTE_SPEAKER_MAP")
        raw_map = data.get("mapping") or {}
        mapping = {int(k): _normalize_role(v) for k, v in raw_map.items()}
    except Exception as exc:  # noqa: BLE001
        logger.warning("说话人映射失败，按「话多的那个是候选人」兜底：%s", exc)
        mapping = {}

    # 兜底：模型没给出有效映射时，用「谁话多谁是候选人」这个朴素但通常正确的规则
    valid = [k for k, v in mapping.items() if v]
    if len(set(mapping.get(k) for k in valid)) < 2:
        counts = {sid: sum(len(t) for t in texts) for sid, texts in by_speaker.items()}
        interviewer = min(counts, key=lambda k: counts[k])
        mapping = {sid: (ROLE_INTERVIEWER if sid == interviewer else ROLE_ME)
                   for sid in by_speaker}
        logger.info("采用兜底映射（话少的当面试官）：%s", mapping)

    logger.info("说话人映射结果：%s（原编号 %s）", mapping, sorted(by_speaker))
    return mapping


def infer_and_segment_by_llm(
    blocks: list[Utterance], *, note_id: int, reporter: ProgressReporter
) -> list[Utterance]:
    """
    降级路径的核心：没有说话人信息，让大模型**边切句边判角色**。

    为什么切句也要交给大模型：讯飞语音听写的标点恢复会把两个人的话连成
    「你好，请先做一个自我介绍面试官好，我叫张三」这样一条串，
    按标点切根本切不出说话人边界。大模型能看出"请先做一个自我介绍"是提问、
    "面试官好，我叫张三"是回答，从而在正确的位置切开。

    防幻觉：要求模型切分后的文本拼回去与原文一致，并用编辑距离校验（阈值 0.75）。
    不一致就整块退化成"候选人说的"，宁可保守，也不要把编出来的内容写进面经。
    """
    result: list[Utterance] = []
    for index, block in enumerate(blocks, 1):
        reporter.emit(60 + int(10 * index / len(blocks)),
                      f"正在切分并判断说话人 {index}/{len(blocks)}")
        prompt = prompt_service.render("INTERVIEW_NOTE_SEGMENT", text=block.text)
        items: list[dict[str, Any]] = []
        try:
            data = _chat_json(prompt, biz_id=note_id, task_type="INTERVIEW_NOTE_SEGMENT")
            raw_items = data.get("items")
            if isinstance(raw_items, list):
                items = [it for it in raw_items if isinstance(it, dict)]
        except Exception as exc:  # noqa: BLE001
            logger.warning("第 %d 块切分失败，整块按候选人处理：%s", index, exc)

        pieces = [(it.get("text") or "").strip() for it in items]
        pieces = [p for p in pieces if p]
        joined = "".join(pieces)

        if pieces and _similarity(joined, block.text) >= 0.75:
            span = max(1, block.end_ms - block.start_ms)
            total = sum(len(p) for p in pieces) or 1
            cursor = block.start_ms
            for piece, item in zip(pieces, items):
                share = int(span * len(piece) / total)
                result.append(Utterance(
                    seq=len(result) + 1,
                    text=piece,
                    start_ms=cursor,
                    end_ms=cursor + share,
                    speaker_id=0,
                    role=_normalize_role(item.get("role")) or ROLE_FALLBACK,
                ))
                cursor += share
        else:
            if items:
                logger.warning(
                    "第 %d 块切分结果与原文不一致（相似度 %.2f），整块按候选人处理",
                    index, _similarity(joined, block.text) if joined else 0.0,
                )
            result.append(Utterance(
                seq=len(result) + 1,
                text=block.text,
                start_ms=block.start_ms,
                end_ms=block.end_ms,
                speaker_id=0,
                role=ROLE_FALLBACK,
            ))

    logger.info("降级路径切分完成：%d 块 → %d 句", len(blocks), len(result))
    return result


def polish_by_llm(
    utterances: list[Utterance], *, note_id: int, reporter: ProgressReporter
) -> None:
    """去口头禅、修口误。本地清洗已做过一遍，这一步负责"说人话"。"""
    batches = _chunked(utterances, 60)
    for index, batch in enumerate(batches, 1):
        reporter.emit(72 + int(10 * index / len(batches)),
                      f"正在清洗口语 {index}/{len(batches)}")
        lines = "\n".join(
            f"{item.seq}|{_ROLE_NAMES.get(item.role, '?')}|{item.clean_text or item.text}"
            for item in batch
        )
        prompt = prompt_service.render("INTERVIEW_NOTE_POLISH", lines=lines)
        try:
            data = _chat_json(prompt, biz_id=note_id, task_type="INTERVIEW_NOTE_POLISH")
            for entry in data.get("items") or []:
                try:
                    seq = int(entry.get("seq"))
                except (TypeError, ValueError):
                    continue
                target = next((u for u in batch if u.seq == seq), None)
                if target is None:
                    continue
                polished = (entry.get("cleanText") or "").strip()
                # 模型偶尔会把句子清空或大改。清空可以接受，
                # 但如果清完只剩一两个字，多半是幻觉，保留本地清洗结果更稳。
                if polished and len(polished) >= max(2, len(target.clean_text or target.text) // 4):
                    target.clean_text = polished
                elif not polished:
                    target.clean_text = ""
        except Exception as exc:  # noqa: BLE001
            logger.warning("第 %d 批口语清洗失败，保留本地清洗结果：%s", index, exc)


def _is_question(text_value: str) -> bool:
    if not text_value:
        return False
    if text_value.rstrip().endswith(("？", "?")):
        return True
    # 用 `in` 而不是 startswith：真实转写里常带前缀，
    # "请你介绍一下这个项目的难点" 以 startswith 判断会漏掉。
    markers = ("介绍一下", "说说", "讲讲", "谈谈", "聊一下", "为什么", "怎么", "如何",
               "什么是", "有没有", "能不能", "是否", "举个例子", "你了解", "你来", "你负责")
    return any(m in text_value for m in markers)


# 问题分类：先用关键词粗判，够前端做筛选了；
# 更细的分类由大模型在 questions_json 的 category 里给出。
_QUESTION_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("INTRO", ("自我介绍", "介绍一下你自己", "介绍下自己")),
    ("ALGO", ("算法", "复杂度", "时间复杂度", "手写", "排序", "链表", "二叉树", "动态规划")),
    ("PROJECT", ("项目", "你做的", "负责", "这块", "业务")),
    ("SCENARIO", ("如果", "假设", "线上", "故障", "怎么设计", "如何设计", "方案")),
    ("REVERSE", ("你有什么想问", "反问", "想问我们")),
]


def classify_question(text_value: str) -> str:
    for label, keywords in _QUESTION_RULES:
        if any(keyword in text_value for keyword in keywords):
            return label
    return "TECH" if _is_question(text_value) else "OTHER"


# ---------------------------------------------------------------------------
#  配对：把逐句对话压成「一问一答」
# ---------------------------------------------------------------------------

# 拼接回答片段时，后半段开头的这些词多半是口头连接词，拼起来反而别扭。
# ⚠️ 刻意**不含**「所以 / 但是 / 因为 / 其实 / 我觉得」——
#    那些是真正的逻辑连接和观点表达，去掉会丢意思。
_FRAGMENT_LEAD_RE = re.compile(r"^(?:然后|就是|那个|这个|那么|完了|接着)\s*[，,]?\s*")


@dataclass
class QaPair:
    """一问一答。question 为空表示候选人先开口（还没被提问）。"""

    question: str
    answer: str
    question_type: str = ""
    start_ms: int = 0


def _join_fragments(parts: list[str]) -> str:
    """
    把同一角色的多段发言拼成一段自然的话。

    拼接点最容易出问题：前一段末尾没有句末标点就直接接下一段，会黏成
    「……做了数据迁移然后我负责的是……」——读起来断不开。所以：
      - 前段末尾缺句末标点时补一个句号
      - 后段开头的「然后 / 就是 / 那个」这类口头连接词抹掉
    """
    out = ""
    for part in parts:
        text_value = (part or "").strip()
        if not text_value:
            continue
        if out:
            text_value = _FRAGMENT_LEAD_RE.sub("", text_value).strip()
            text_value = text_value.lstrip("，。！？、；：,.!?;:）)】》>")
            if not text_value:
                continue
            if out[-1] not in "。！？；：!?;:":
                out += "。"
        out += text_value
    return out.strip()


def pair_qa_turns(utterances: list[Utterance]) -> list[QaPair]:
    """
    把逐句对话压成「一问一答」。

    真实面试对话的形态决定了规则：
      - **面试官会连问几句**（先问一句，候选人刚答一半又追问）→ 合并成同一个问题
      - **候选人的回答被切成很多句** → 全部合并成一段，这正是用户要的"拼成一段"
      - **候选人先开口**（自我介绍常常先于提问）→ question 留空，单独成条
      - **面试官最后没有对应回答**（面试结束、反问环节）→ answer 留空
    """
    pairs: list[QaPair] = []
    questions: list[str] = []
    answers: list[str] = []
    start_ms = 0
    question_type = ""

    def flush() -> None:
        nonlocal questions, answers, start_ms, question_type
        if not questions and not answers:
            return
        pairs.append(QaPair(
            question=_join_fragments(questions),
            answer=_join_fragments(answers),
            question_type=question_type,
            start_ms=start_ms,
        ))
        questions, answers = [], []
        start_ms = 0
        question_type = ""

    for item in utterances:
        text_value = (item.clean_text or item.text or "").strip()
        if not text_value:
            continue
        if item.role == ROLE_INTERVIEWER:
            # 已经攒了回答，说明上一轮问答结束了，先落一条
            if answers:
                flush()
            if not questions:
                start_ms = item.start_ms
                question_type = item.question_type or ""
            questions.append(text_value)
        else:
            answers.append(text_value)
    flush()
    return pairs


def build_qa_text(pairs: list[QaPair]) -> str:
    """
    渲染成「面试官：/ 我：」交替的正文。

    用 Markdown 的加粗标签：正文是当 Markdown 渲染的，
    纯文本的「面试官：xxx」和「我：yyy」写在相邻两行会被合成**同一段**，
    看起来就是「面试官：…… 我：……」黏在一起，读不出问答边界。
    中间空一行 + 标签加粗，才能既分开又醒目。
    """
    blocks: list[str] = []
    for pair in pairs:
        if pair.question:
            blocks.append(f"**面试官：**{pair.question}")
        if pair.answer:
            blocks.append(f"**我：**{pair.answer}")
    return "\n\n".join(blocks)


# 每组问答送进大模型时的字符上限。一组回答动辄上千字，攒太多会让模型丢细节。
_QA_POLISH_BUDGET = 4000
# 润色后长度低于原长这个比例就认为"模型把内容删过头了"，保留原文更稳。
_QA_SHRINK_FLOOR = 0.35
# 超过这个比例则认为模型在自行补充内容（幻觉），同样保留原文。
_QA_GROW_CEILING = 1.35


def polish_qa_by_llm(
    pairs: list[QaPair],
    *,
    note_id: int,
    reporter: ProgressReporter,
    progress_range: tuple[int, int] = (86, 96),
) -> list[QaPair]:
    """
    成段润色：「面试官问 + 候选人答」逐组改写成干净的书面表达。

    为什么要在逐句清洗之外再做一遍：
      逐句润色受「不合并也不拆分句子」的约束，看不到上下文，
      所以「然后……然后……然后……」这种**跨句**的口头禅它改不动 ——
      而那恰恰是用户觉得"还是有口语味"的主要原因。
      这里把合并后的整段交给模型，它才可能把语序理顺、把重复合并。

    容错：任何一组润色结果异常（空、删过头、明显加料）都退回原文，
    保证这一步最差也只是"没变好"，不会"变坏"。
    """
    if not pairs:
        return pairs

    start, end = progress_range
    span = max(1, end - start)

    # 按字符预算分批，而不是固定条数 —— 有的组一句话，有的组上千字
    batches: list[list[int]] = []
    current: list[int] = []
    current_len = 0
    for index, pair in enumerate(pairs):
        size = len(pair.question) + len(pair.answer)
        if current and current_len + size > _QA_POLISH_BUDGET:
            batches.append(current)
            current, current_len = [], 0
        current.append(index)
        current_len += size
    if current:
        batches.append(current)

    changed = 0
    for batch_no, indexes in enumerate(batches, 1):
        reporter.emit(start + int(span * batch_no / len(batches)),
                      f"正在润色问答 {batch_no}/{len(batches)}")
        payload = [
            {"i": i, "q": pairs[i].question, "a": pairs[i].answer}
            for i in indexes
        ]
        prompt = prompt_service.render(
            "INTERVIEW_NOTE_QA_POLISH",
            items=json.dumps(payload, ensure_ascii=False),
        )
        try:
            data = _chat_json(prompt, biz_id=note_id, task_type="INTERVIEW_NOTE_QA_POLISH")
        except Exception as exc:  # noqa: BLE001
            logger.warning("第 %d 批问答润色失败，保留原文：%s", batch_no, exc)
            continue

        for entry in data.get("items") or []:
            try:
                target_index = int(entry.get("i"))
            except (TypeError, ValueError):
                continue
            if not (0 <= target_index < len(pairs)):
                continue
            pair = pairs[target_index]
            new_q = (entry.get("q") or "").strip()
            new_a = (entry.get("a") or "").strip()

            # 问题：变短一点是好事（去掉口头语），变空或暴涨都退回
            if new_q and len(new_q) >= max(4, len(pair.question) // 4):
                if len(new_q) <= max(20, len(pair.question) * _QA_GROW_CEILING):
                    pair.question = new_q

            # 回答：做双向长度护栏
            original_len = len(pair.answer)
            if new_a and original_len:
                ratio = len(new_a) / original_len
                if _QA_SHRINK_FLOOR <= ratio <= _QA_GROW_CEILING:
                    pair.answer = new_a
                    changed += 1
                else:
                    logger.info("第 %d 组回答润色比例异常（%.2f），保留原文", target_index, ratio)
            elif new_a and not original_len:
                pair.answer = new_a

    logger.info("问答润色完成：%d 组中 %d 组被改写", len(pairs), changed)
    return pairs


def build_note(
    utterances: list[Utterance],
    *,
    note_id: int,
    company: str,
    position: str,
    reporter: ProgressReporter,
) -> dict[str, Any]:
    """生成面经正文、问题清单与经验点。长文本按角色拼成对话稿，超长则截断。"""
    reporter.emit(85, "正在生成面经")
    transcript_lines: list[str] = []
    for item in utterances:
        content = item.clean_text or item.text
        if not content:
            continue
        stamp = f"[{item.start_ms // 1000 // 60:02d}:{item.start_ms // 1000 % 60:02d}]"
        transcript_lines.append(f"{stamp} {_ROLE_NAMES.get(item.role, '?')}：{content}")
    transcript = "\n".join(transcript_lines)

    # 一份面试记录动辄上万字，超长会让模型丢细节，这里按上限截断并明确告知
    limit = 24000
    if len(transcript) > limit:
        logger.info("面试记录 %d 字，超出单次上限，截断到 %d 字", len(transcript), limit)
        transcript = transcript[:limit] + "\n……（后文因长度限制省略）"

    prompt = prompt_service.render(
        "INTERVIEW_NOTE_SUMMARY",
        company=company or "（未填写）",
        position=position or "（未填写）",
        transcript=transcript,
    )
    data = _chat_json(prompt, biz_id=note_id, task_type="INTERVIEW_NOTE_SUMMARY")
    return {
        "title": (data.get("title") or "").strip(),
        "summary": (data.get("summary") or "").strip()[:600],
        "questions": data.get("questions") or [],
        "highlights": data.get("highlights") or [],
        "content": data.get("content") or "",
    }


# ---------------------------------------------------------------------------
#  数据库
# ---------------------------------------------------------------------------

def _load_note(note_id: int) -> dict[str, Any]:
    with get_engine().connect() as conn:
        row = conn.execute(
            text(
                "SELECT id, title, company, position, file_name, file_path, file_type "
                "FROM bb_interview_note WHERE id = :id"
            ),
            {"id": note_id},
        ).fetchone()
    if row is None:
        raise ValueError(f"面经记录不存在：#{note_id}")
    return {
        "id": row[0], "title": row[1], "company": row[2], "position": row[3],
        "fileName": row[4], "filePath": row[5], "fileType": row[6],
    }


def _update_note(note_id: int, **fields: Any) -> None:
    if not fields:
        return
    params: dict[str, Any] = {"id": note_id}
    assignments: list[str] = []
    for key, value in fields.items():
        column = re.sub(r"(?<!^)(?=[A-Z])", "_", key).lower()
        assignments.append(f"`{column}` = :{key}")
        params[key] = value
    # JSON 列要传字符串，否则驱动会报类型错误
    for key in ("rawJson", "questionsJson", "highlightsJson"):
        if key in params and params[key] is not None and not isinstance(params[key], str):
            params[key] = json.dumps(params[key], ensure_ascii=False)
    with get_engine().begin() as conn:
        conn.execute(
            text(f"UPDATE bb_interview_note SET {', '.join(assignments)} WHERE id = :id"),
            params,
        )


def _save_turns(note_id: int, utterances: list[Utterance]) -> None:
    keep = [u for u in utterances if (u.clean_text or u.text).strip()]
    with get_engine().begin() as conn:
        conn.execute(text("DELETE FROM bb_interview_note_turn WHERE note_id = :id"), {"id": note_id})
        for item in keep:
            conn.execute(
                text(
                    "INSERT INTO bb_interview_note_turn "
                    "(note_id, seq, role, start_ms, end_ms, raw_text, clean_text, removed_words, question_type) "
                    "VALUES (:note_id, :seq, :role, :start_ms, :end_ms, :raw_text, :clean_text, :removed_words, :question_type)"
                ),
                {
                    "note_id": note_id,
                    "seq": item.seq,
                    "role": item.role or ROLE_FALLBACK,
                    "start_ms": item.start_ms,
                    "end_ms": item.end_ms,
                    "raw_text": item.text,
                    "clean_text": item.clean_text,
                    "removed_words": item.removed_words[:300],
                    "question_type": item.question_type,
                },
            )
    logger.info("面经 #%s 已保存 %d 条对话", note_id, len(keep))


# ---------------------------------------------------------------------------
#  主流水线
# ---------------------------------------------------------------------------

def _absolute_path(stored: str) -> Path:
    """上传目录里的相对路径 → 绝对路径。"""
    from app.config import get_settings

    settings = get_settings()
    root = Path(settings.upload_dir)
    candidate = Path(stored)
    return candidate if candidate.is_absolute() else root / stored


def _make_reporter(emit: EmitFn, note_id: int) -> ProgressReporter:
    """
    进度双写：既推 SSE（前端实时看），也写数据库（刷新页面还能看到）。

    为什么值得多这一步：面经是全项目最慢的一条流水线 —— 等讯飞转写要十几分钟，
    期间浏览器可能刷新、网络可能抖动。SSE 一断，如果进度只存在于内存里，
    用户看到的就是"卡在 45% 不动了"，只能重来。写库之后进度是持久的。

    写库按 2 秒节流，避免转写轮询期间频繁 UPDATE。
    """
    reporter = ProgressReporter(emit)
    original = reporter.emit
    state = {"at": 0.0, "progress": -1}

    def emit_and_persist(progress: int, stage: str = "") -> None:
        original(progress, stage)
        now = time.time()
        if progress == state["progress"] and stage == "":
            return
        if now - state["at"] < 2.0 and progress < 100:
            return
        state["at"] = now
        state["progress"] = progress
        try:
            _update_note(note_id, progress=progress, stage=(stage or "")[:120])
        except Exception as exc:  # noqa: BLE001
            logger.warning("写面经进度失败（不影响主流程）：%s", exc)

    reporter.emit = emit_and_persist  # type: ignore[method-assign]
    return reporter


def run_generate_note(payload: dict[str, Any], emit: EmitFn) -> None:
    """
    入口：包一层 try/except，**把失败写回面经记录**，然后再抛给 SSE。

    为什么必须写回（这是真实踩过的坑）：
    面经的状态是「双写」的 —— SSE 给前端实时看，数据库给刷新页面兜底。
    但以前这里没有 try/except，流水线抛异常时**只有 SSE 报错**，
    数据库里的记录永远停在「转写中」，刷新多少次都还在转。
    用户看到的现象就是「卡住了」，而实际上 20 分钟前就已经失败了。

    教训：凡是"把进度落库当作可靠性手段"的地方，**失败路径也必须落库**，
    否则最需要看到结果的场景（失败）恰恰看不到。
    """
    note_id = int(payload.get("noteId") or 0)
    try:
        _generate_note(note_id, payload, emit)
    except Exception as exc:  # noqa: BLE001
        if note_id:
            try:
                _update_note(
                    note_id,
                    status=NOTE_STATUS_FAILED,
                    progress=100,
                    stage=f"失败：{type(exc).__name__}",
                    errorMsg=f"{type(exc).__name__}: {exc}"[:1000],
                )
                logger.info("面经 #%s 已标记为失败", note_id)
            except Exception as inner:  # noqa: BLE001
                logger.error("写回面经失败状态时又出错：%s", inner)
        raise


def _generate_note(note_id: int, payload: dict[str, Any], emit: EmitFn) -> None:
    """面经流水线本体。失败由外层的 run_generate_note 负责落库。"""
    if not note_id:
        raise ValueError("缺少 noteId")

    reporter = _make_reporter(emit, note_id)
    note = _load_note(note_id)
    relative = payload.get("filePath") or note["filePath"]
    if not relative:
        raise ValueError("面经记录没有关联音频文件")

    audio_path = _absolute_path(relative)
    if not audio_path.exists():
        raise ValueError(f"音频文件不存在：{audio_path}")

    logger.info("开始面经流水线 #%s 文件=%s", note_id, audio_path)
    _update_note(note_id, status=NOTE_STATUS_TRANSCRIBING, progress=2, stage="准备中", errorMsg="")

    duration_ms = _audio_duration_ms(audio_path)
    if duration_ms and duration_ms < 2000:
        raise ValueError(f"音频只有 {duration_ms} 毫秒，太短了，请上传完整的面试录音")
    reporter.emit(5, f"音频时长约 {duration_ms / 1000 / 60:.1f} 分钟，开始转写")

    engine = ""
    role_source = ""
    utterances: list[Utterance] = []
    lfasr_note = ""
    ost_note = ""

    # ---- 1. 转写：优先「极速录音转写」，再退「语音转写」，最后退「语音听写」 ----
    #
    # 三级顺序是有讲究的：
    #   极速录音转写（ost）—— 服务端异步，1 小时音频约 1 分钟，自带角色分离 ✅ 首选
    #   语音转写（lfasr）  —— 同样异步且有角色分离，但慢一些；留给只开了这个服务的账号
    #   语音听写（iat）    —— 降级兜底，必须按 1 倍速发送音频（30 分钟录音要 30 分钟），
    #                         而且没有说话人信息，只能靠大模型事后推断角色。
    ost_credentials = resolve_ost_credentials()
    if ost_credentials:
        try:
            reporter.emit(5, "使用讯飞极速录音转写（长音频·角色分离）")
            utterances = transcribe_with_ost(audio_path, reporter=reporter,
                                             credentials=ost_credentials)
            engine = "OST"
            role_source = "OST"
        except OstUnavailable as exc:
            logger.warning("极速录音转写不可用：%s", exc)
            ost_note = str(exc)
        except Exception as exc:  # noqa: BLE001
            logger.exception("极速录音转写异常，尝试下一级")
            ost_note = f"{type(exc).__name__}: {exc}"
    else:
        ost_note = ("没有找到「极速录音转写」的凭据（讯飞每个服务的 APIKey/APISecret 是独立的）。"
                    "到「AI 配置」新增一条 ASR 能力、厂商选「极速录音转写大模型（角色分离）」即可启用。")
        logger.info("未配置极速录音转写凭据，尝试语音转写")

    if not utterances:
        lfasr_credentials = resolve_lfasr_credentials()
        if lfasr_credentials:
            try:
                reporter.emit(5, "使用讯飞语音转写（长音频·角色分离）")
                utterances = transcribe_with_lfasr(audio_path, lfasr_credentials, reporter=reporter)
                engine = "LFASR"
                role_source = "LFASR"
            except LfasrUnavailable as exc:
                logger.warning("语音转写不可用，降级为语音听写：%s", exc)
                lfasr_note = str(exc)
            except Exception as exc:  # noqa: BLE001
                logger.exception("语音转写异常，降级为语音听写")
                lfasr_note = f"{type(exc).__name__}: {exc}"
        else:
            lfasr_note = ("没有找到【语音转写】的专用凭据（讯飞每个服务的 APIKey/APISecret 是独立的）。"
                          "到「AI 配置」里新增一条 ASR 能力、厂商选「讯飞语音转写」的配置即可启用。")
            logger.info("未配置语音转写凭据，直接使用语音听写降级模式")

    if not utterances:
        reporter.emit(5, "降级：使用语音听写模式（无说话人分离，且需按 1 倍速处理）")
        utterances = transcribe_with_iat(audio_path, reporter=reporter)
        engine = "IAT"
        role_source = "LLM"

    if not utterances:
        raise ValueError(
            "没有从音频里识别出任何文字。请确认录音里有人说话、音量正常，"
            "且格式是 mp3/wav/m4a/flac/opus 之一。"
        )

    _update_note(
        note_id,
        status=NOTE_STATUS_TRANSCRIBED,
        progress=55,
        stage=f"转写完成，共 {len(utterances)} 句",
        engine=engine,
        roleSource=role_source,
        durationMs=duration_ms,
        speakerCount=len({u.speaker_id for u in utterances}),
        rawJson=[{
            "seq": u.seq, "text": u.text, "startMs": u.start_ms,
            "endMs": u.end_ms, "speaker": u.speaker_id,
        } for u in utterances],
    )

    # ---- 2. 角色判定 ----
    if role_source == "OST" and _LAST_OST_PIECES > 1:
        # 极速转写分片上传时，每片的说话人编号是独立分配的
        #（编号已按「片号*100 + 片内编号」隔离），所以**按片分别问大模型**
        # 「这一片里谁是面试官」。一次全问容易被多个编号绕晕。
        groups: dict[int, list[Utterance]] = {}
        for item in utterances:
            groups.setdefault(item.speaker_id // 100, []).append(item)
        logger.info("极速转写分了 %d 片，逐片判定角色", len(groups))
        for piece_index, group in sorted(groups.items()):
            mapping = map_speakers_by_llm(group, note_id=note_id, reporter=reporter)
            for item in group:
                item.role = mapping.get(item.speaker_id) or ROLE_FALLBACK
    elif role_source in ("OST", "LFASR"):
        # 引擎已经切好句并给出说话人编号，只需要把编号映射到"面试官/我"
        mapping = map_speakers_by_llm(utterances, note_id=note_id, reporter=reporter)
        for item in utterances:
            item.role = mapping.get(item.speaker_id) or ROLE_FALLBACK
    else:
        # 降级路径：没有说话人信息，而且标点也不可靠，
        # 所以这一步同时负责「切句」和「判角色」，会返回新的句子列表
        utterances = infer_and_segment_by_llm(utterances, note_id=note_id, reporter=reporter)

    for item in utterances:
        if item.role == ROLE_INTERVIEWER:
            item.question_type = classify_question(item.text)

    # ---- 3. 本地清洗（确定性，先做） ----
    for item in utterances:
        cleaned, removed = clean_text_locally(item.text)
        item.clean_text = cleaned
        item.removed_words = "/".join(removed)[:300]

    # ---- 4. 大模型润色 ----
    polish_by_llm(utterances, note_id=note_id, reporter=reporter)

    # 清洗后为空的句子直接丢掉，否则前端会看到一排空行
    utterances = [u for u in utterances if (u.clean_text or "").strip()]
    if not utterances:
        raise ValueError("清洗后没有剩下有效内容，可能是录音质量太差或几乎没人说话")
    # 重新编号，保证 seq 连续
    for index, item in enumerate(utterances, 1):
        item.seq = index

    _update_note(note_id, status=NOTE_STATUS_SUMMARIZING, progress=82,
                 stage="正在生成面经", turnCount=len(utterances))

    # ---- 5. 生成面经 ----
    result = build_note(
        utterances, note_id=note_id,
        company=note["company"] or "", position=note["position"] or "",
        reporter=reporter,
    )

    questions = result["questions"]
    if not isinstance(questions, list):
        questions = []

    # ---- 5b. 配对成「一问一答」正文 ----
    #
    # 用户要读的是「面试官：/ 我：」这样一问一答、且把**同一问题的多段回答合并成一段**
    # 的形式，而不是逐句流水账。配对是纯确定性的（不依赖大模型），
    # 所以即使后面的润色失败，正文也一定出得来 —— 这是刻意的：正文不能依赖 LLM。
    pairs = pair_qa_turns(utterances)
    logger.info("面经配对：%d 句 → %d 组问答", len(utterances), len(pairs))

    # ---- 5c. 成段润色 ----
    #
    # 逐句润色看不到上下文，改不动跨句的"然后……然后……"；
    # 这里拿到合并后的整段回答，才可能理顺语序、合并重复、去掉口头禅。
    # 失败时自动退回配对原文（见函数内的双向长度护栏）。
    try:
        pairs = polish_qa_by_llm(pairs, note_id=note_id, reporter=reporter)
    except Exception as exc:  # noqa: BLE001
        logger.warning("问答成段润色失败，使用配对原文：%s", exc)

    qa_text = build_qa_text(pairs)
    logger.info("面经正文：%d 组问答，共 %d 字", len(pairs), len(qa_text))

    title = result["title"] or _default_title(note)
    _save_turns(note_id, utterances)
    _update_note(
        note_id,
        status=NOTE_STATUS_DONE,
        progress=100,
        stage="已完成",
        title=title[:200],
        summary=result["summary"],
        # content 放配对问答正文（这是面经的主体，界面上「面经」页签直接渲染它）
        content=qa_text,
        # 大模型那份 Markdown 复盘（面试流程/问题要点/建议）留档备查，
        # 不放进正文 —— 它和上面的问答正文有重叠，混在一起反而难读。
        rawJson={"summaryMarkdown": result["content"]},
        questionsJson=questions,
        highlightsJson=result["highlights"] if isinstance(result["highlights"], list) else [],
        turnCount=len(utterances),
        # 问题数按「问答组」算，比"面试官说了几句"更贴近用户认知
        questionCount=sum(1 for p in pairs if p.question),
        errorMsg="",
    )

    logger.info(
        "面经 #%s 完成：引擎=%s 角色来源=%s 句数=%d 问答组=%d",
        note_id, engine, role_source, len(utterances), len(pairs),
    )
    emit("done", {
        "noteId": note_id,
        "title": title,
        "engine": engine,
        "roleSource": role_source,
        "turnCount": len(utterances),
        "questionCount": sum(1 for p in pairs if p.question),
        "durationMs": duration_ms,
        # 只有引擎原生给了角色（OST/LFASR）才算没降级；IAT 是靠大模型猜的
        "degraded": role_source not in ("OST", "LFASR"),
        "degradeReason": ost_note or lfasr_note,
    })


def _default_title(note: dict[str, Any]) -> str:
    company = note["company"] or "面试"
    position = note["position"] or ""
    stamp = time.strftime("%m-%d")
    return f"{company}{position}面经（{stamp}）".strip()
