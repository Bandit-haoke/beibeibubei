# -*- coding: utf-8 -*-
"""
单独复现：面经 #3 那段音频的第 1 块为什么会失败。

只跑第 1 块（约 32 秒），避免又跑 30 分钟。
"""
import asyncio
import sys
import time
import pathlib

import pathlib as _pl  # noqa: E402
ROOT = _pl.Path(__file__).resolve().parents[1]  # 本脚本位于 <root>/scripts/
sys.path.insert(0, str(ROOT / 'beibei-agent'))

from app.services.asr import (
    IAT_SAMPLE_RATE, _audio_level, _split_pcm, _transcribe_segment,
    resolve_xfyun_credentials, transcode_to_pcm16k,
)

# 用法：python repro_note_asr.py <音频文件路径>
if len(sys.argv) < 2:
    raise SystemExit('用法：python repro_note_asr.py <音频文件路径>')
AUDIO = pathlib.Path(sys.argv[1])


def main() -> None:
    print('文件:', AUDIO, AUDIO.exists())
    raw = AUDIO.read_bytes()
    print('大小: %.1f MB' % (len(raw) / 1024 / 1024))

    t0 = time.time()
    pcm = transcode_to_pcm16k(raw, suffix='.mp3')
    print('转码: %.1f 秒音频，耗时 %.1fs' % (len(pcm) / 2 / IAT_SAMPLE_RATE, time.time() - t0))

    segs = _split_pcm(pcm)
    print('切成 %d 段' % len(segs))

    cred = resolve_xfyun_credentials()
    print('凭据来源:', cred.source)

    for idx in (0, 1, 2):
        seg = segs[idx]
        rms, peak = _audio_level(seg)
        print()
        print('--- 第 %d 段：%.1f 秒  RMS=%.1f 峰值=%.1f ---'
              % (idx + 1, len(seg) / 2 / IAT_SAMPLE_RATE, rms, peak))
        t1 = time.time()
        try:
            text = asyncio.run(_transcribe_segment(seg, cred))
            print('    ✅ 成功，耗时 %.1fs，识别 %d 字' % (time.time() - t1, len(text)))
            print('    内容: %s' % (text[:120] or '(空)'))
        except Exception as exc:
            print('    🔴 失败，耗时 %.1fs' % (time.time() - t1))
            print('    %s: %s' % (type(exc).__name__, str(exc)[:300]))


if __name__ == '__main__':
    main()
