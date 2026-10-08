# -*- coding: utf-8 -*-
"""
诊断：同一段音频，不同长度下的识别成功率。

背景：面经降级路径把长录音切成 ~35 秒一段发给讯飞语音听写，
      但实测约 31% 的段会以「server read msg timeout」被服务端断开，
      而且断开时机都在发送到 ~27 秒左右（音频长 33 秒）。

假设：讯飞语音听写单会话对音频时长有实际限制（文档写 60 秒，但实测更短）。
验证：把同一个失败段裁成 10/15/20/25/30 秒，各试一次，看多长开始失败。
"""
import asyncio
import sys
import time

import pathlib as _pl  # noqa: E402
ROOT = _pl.Path(__file__).resolve().parents[1]  # 本脚本位于 <root>/scripts/
sys.path.insert(0, str(ROOT / 'beibei-agent'))

from app.services.asr import (
    IAT_SAMPLE_RATE, _audio_level, _split_pcm, _transcribe_segment,
    resolve_xfyun_credentials, transcode_to_pcm16k,
)

# 用法：python diag_iat_duration.py <音频文件路径>
if len(sys.argv) < 2:
    raise SystemExit('用法：python diag_iat_duration.py <音频文件路径>')
AUDIO = sys.argv[1]


def main() -> None:
    raw = open(AUDIO, 'rb').read()
    pcm = transcode_to_pcm16k(raw, suffix='.mp3')
    segs = _split_pcm(pcm)

    # 20 号段在实测中是失败的，而且能量正常
    seg = segs[19]
    rms, peak = _audio_level(seg)
    print('取样：第 20 段，%.1f 秒，RMS=%.1f 峰值=%d' % (len(seg) / 2 / IAT_SAMPLE_RATE, rms, peak))
    print()
    print('===== 逐步加长，看从多长开始失败 =====')
    cred = resolve_xfyun_credentials()
    for sec in (10, 15, 20, 25, 30):
        n = sec * IAT_SAMPLE_RATE * 2
        piece = seg[:n]
        t0 = time.time()
        try:
            text = asyncio.run(_transcribe_segment(piece, cred))
            print('  %2d 秒 → ✅ 成功（%.1fs，%d 字）%s'
                  % (sec, time.time() - t0, len(text), text[:40]))
        except Exception as exc:
            print('  %2d 秒 → ❌ 失败（%.1fs）%s'
                  % (sec, time.time() - t0, str(exc)[:120]))


if __name__ == '__main__':
    main()
