"""User-started, individually confirmed wake-word recordings; never runs unattended."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import wave

from websockets.asyncio.client import connect


async def capture(url, seconds):
    chunks = []
    async with connect(url, max_size=None) as ws:
        header = json.loads(await asyncio.wait_for(ws.recv(), 5))
        if header.get('encoding') != 'pcm_16000_16_1' or not header.get('online'):
            raise RuntimeError('麦克风不在线或格式不符合 16 kHz 单声道 PCM')
        print('录音中；Ctrl+C 取消本条。', flush=True)
        started = time.monotonic()
        while time.monotonic() - started < seconds:
            packet = await asyncio.wait_for(ws.recv(), 5)
            if isinstance(packet, bytes):
                chunks.append(packet)
    return b''.join(chunks)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True)
    parser.add_argument('--url', default='ws://127.0.0.1:8093/ws/audio/input?delivery=continuous&pre_roll_ms=0')
    parser.add_argument('--seconds', type=float, default=4)
    parser.add_argument('--split', choices=['calibration', 'validation'], default='validation')
    args = parser.parse_args()
    if not sys.stdin.isatty():
        parser.error('必须由用户在交互式终端启动；SSH 请使用 -tt。')
    if not 1 <= args.seconds <= 10:
        parser.error('--seconds 应在 1 到 10 秒之间')
    root = Path(args.output)
    print('用途：建立带人工标签的唤醒正/反样本。每条均经你确认才录音；q 结束。')
    print('正样本包含“你好 M1”；反样本包含近似词、其他语音或背景噪声。')
    print('若机器人正在回应，请等播放结束后再录下一条。校准集与验收集应分别采集。')
    if input('输入 START 创建数据集；其他输入退出：').strip() != 'START':
        return
    root.mkdir(parents=True, exist_ok=False, mode=0o700)
    manifest = dict(schema='m1-wake-dataset/v1', user_initiated=True, split=args.split, samples=[])
    path = root / 'manifest.json'
    while True:
        choice = input('下一条类型：p 正样本 / n 反样本 / q 结束：').strip().lower()
        if choice == 'q':
            break
        if choice not in ['p', 'n']:
            continue
        note = input('可选备注（说话人、距离、噪声等；回车跳过）：').strip()
        if input('按回车开始本条录音；输入 q 返回菜单：').strip():
            continue
        try:
            pcm = asyncio.run(capture(args.url, args.seconds))
        except KeyboardInterrupt:
            print('\n本条已取消；未保存。')
            continue
        except Exception as exc:
            print('采集失败，本条未保存：', exc)
            continue
        if input('保留此样本？y 保留；其他输入丢弃：').strip().lower() != 'y':
            continue
        name = f'{len(manifest["samples"]):04d}-{"positive" if choice == "p" else "negative"}.wav'
        target = root / name
        with wave.open(str(target), 'wb') as wav:
            wav.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
            wav.writeframes(pcm)
        os.chmod(target, 0o600)
        manifest['samples'].append(dict(file=name, label=choice == 'p', note=note,
            sha256=hashlib.sha256(target.read_bytes()).hexdigest(), duration_seconds=len(pcm)/32000))
        path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
        os.chmod(path, 0o600)
        positives = sum(x['label'] for x in manifest['samples'])
        print(f'已保存：正样本 {positives}，反样本 {len(manifest["samples"])-positives}')
    print('数据集：', path if path.exists() else '未保留任何样本')


if __name__ == '__main__':
    main()
