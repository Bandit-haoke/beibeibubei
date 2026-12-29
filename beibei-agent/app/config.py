"""
背备不悲 · beibei-agent 全局配置

所有配置来自 beibei-agent/.env（模板见 .env.example）。
带默认值的字段保证在 .env 缺失时也能启动，便于首次运行排查问题。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from urllib.parse import quote_plus

from pydantic_settings import BaseSettings, SettingsConfigDict

# beibei-agent 目录（app 的上一级）
BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ---------------- 服务 ----------------
    agent_host: str = "127.0.0.1"
    agent_port: int = 8000
    internal_token: str = "change_me"
    # API Key 的 AES 加密口令，必须与 Java 侧 beibei.security.secret 完全一致
    secret_key: str = ""
    log_level: str = "INFO"
    debug: bool = True

    # ---------------- MySQL ----------------
    mysql_host: str = "192.168.1.100"
    mysql_port: int = 3306
    mysql_user: str = "root"
    mysql_password: str = ""
    mysql_db: str = "beibei"

    # ---------------- Milvus ----------------
    milvus_host: str = "192.168.1.100"
    milvus_port: int = 19530
    milvus_collection_prefix: str = "bb_chunk"
    milvus_partition_prefix: str = "kb_"

    # ---------------- 向量化 ----------------
    embedding_model: str = "BAAI/bge-m3"
    embedding_dim: int = 1024
    embedding_device: str = "cuda"
    embedding_batch_size: int = 16

    # ---------------- OCR ----------------
    ocr_lang: str = "ch"
    ocr_use_gpu: bool = False

    # ---------------- 分块打标 ----------------
    # 低置信度分块交给 LLM 复核时的并发数。单块一次调用、最多 40 块，
    # 串行要几十秒到几分钟；并发 4 路总耗时约降到 1/4。
    tag_llm_concurrency: int = 4

    # ---------------- 批量 LLM 任务并发 ----------------
    # 判分（每道主观题一次调用）、出题自检（每道题一次调用）的并发数。
    # 串行判 30 道主观题要几分钟，并发后总耗时约降到 1/N。
    llm_concurrency: int = 4

    # ---------------- LLM ----------------
    llm_provider: str = "deepseek"
    # 无 API Key 时的演示模式：用本地 Mock 模型跑通全链路（不是假数据，
    # 而是真的从材料里抽句子出题）。配好真实 Key 后把它关掉即可。
    llm_mock: bool = False
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_api_key: str = ""
    deepseek_model: str = "deepseek-chat"

    # ---------------- ASR ----------------
    xfyun_app_id: str = ""
    xfyun_api_key: str = ""
    xfyun_api_secret: str = ""

    # 面经降级路径（语音听写）的分片并发数。
    #
    # 讯飞听写是流式接口，音频必须按 1 倍速发送，单段耗时 ≈ 音频时长。
    # 串行跑 52 段要 30 分钟；开并发能把总耗时降到「段数 ÷ 并发数」。
    # 默认 5 是保守值：讯飞按「并发路数」限流，开太高容易被拒绝。
    # 若日志出现大量 11203/10165 之类错误就调小；网络好、额度足可试 8~10。
    iat_concurrency: int = 5

    # ---------------- 媒体 ----------------
    ffmpeg_path: str = "ffmpeg"

    # ---------------- RAG ----------------
    rag_top_k: int = 8
    rag_hybrid_enabled: bool = True
    rag_rrf_k: int = 60
    chunk_size: int = 700
    chunk_overlap: int = 105

    # ---------------- 路径 ----------------
    upload_dir: str = "D:/beibei-data/upload"

    # ================== 派生属性 ==================

    @property
    def mysql_url(self) -> str:
        """SQLAlchemy 连接串（密码做 URL 编码，防止特殊字符炸掉连接串）。"""
        pwd = quote_plus(self.mysql_password)
        user = quote_plus(self.mysql_user)
        return (
            f"mysql+pymysql://{user}:{pwd}"
            f"@{self.mysql_host}:{self.mysql_port}/{self.mysql_db}"
            f"?charset=utf8mb4"
        )

    @property
    def mysql_url_server(self) -> str:
        """不带库名的连接串，用于建库前探测。"""
        pwd = quote_plus(self.mysql_password)
        user = quote_plus(self.mysql_user)
        return (
            f"mysql+pymysql://{user}:{pwd}"
            f"@{self.mysql_host}:{self.mysql_port}/?charset=utf8mb4"
        )

    @property
    def milvus_uri(self) -> str:
        return f"http://{self.milvus_host}:{self.milvus_port}"

    @property
    def embed_model_key(self) -> str:
        """模型名归一化：BAAI/bge-m3 → bge_m3"""
        short = self.embedding_model.split("/")[-1].lower()
        return short.replace("-", "_").replace(".", "_")

    @property
    def chunk_collection(self) -> str:
        """分块向量集合名，由 embedding 模型决定（硬约束 1 的落地点）。"""
        return f"{self.milvus_collection_prefix}_{self.embed_model_key}"

    @property
    def question_collection(self) -> str:
        """题目向量集合名，用于出题查重。"""
        return f"bb_question_{self.embed_model_key}"

    def partition(self, kb_id: int) -> str:
        """知识库分区名（Milvus partition 内隔离，检索更准）。"""
        return f"{self.milvus_partition_prefix}{kb_id}"

    @property
    def upload_path(self) -> Path:
        return Path(self.upload_dir)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
