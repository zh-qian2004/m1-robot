"""Operator-controlled paired audio capture, without changing running services."""
import argparse
import asyncio
import audioop
import json
import os
import time
import wave
from pathlib import Path
from websockets.asyncio.client import connect


async def record(directory):
    stop = asyncio.Event()
    print('开始录音。你可以自由测试；按回车停止（最长5分钟）。', flush=True)
    async def read_stop():
        await asyncio.to_thread(input)
        stop.set()

    async def stream(port):
        frames = 0
        last_print = 0
        wav_path = directory / f'{port}.wav'
        with wave.open(str(wav_path), 'wb') as wav, open(directory / f'{port}.jsonl', 'w') as log:
            os.chmod(wav_path, 0o600)
            os.chmod(directory / f'{port}.jsonl', 0o600)
            wav.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
            async with connect(f'ws://127.0.0.1:{port}/ws/audio/input?delivery=continuous&pre_roll_ms=0', max_size=None) as ws:
                header = json.loads(await asyncio.wait_for(ws.recv(), 5))
                if header.get('encoding') != 'pcm_16000_16_1' or not header.get('online'):
                    raise RuntimeError(f'{port}: microphone offline or unexpected encoding')
                log.write(json.dumps({'received_at': time.time(), **header}) + '\n')
                while not stop.is_set():
                    try:
                        packet = await asyncio.wait_for(ws.recv(), .5)
                    except asyncio.TimeoutError:
                        continue
                    if isinstance(packet, bytes):
                        wav.writeframesraw(packet)
                        frames += len(packet) // 2
                        if port == 8093 and time.monotonic() - last_print > 5:
                            print(f'录音 {frames/16000:.1f}s，当前幅度 RMS={audioop.rms(packet,2)}', flush=True)
                            last_print = time.monotonic()
                    else:
                        log.write(json.dumps({'received_at': time.time(), **json.loads(packet)}) + '\n')
        print(f'{port}: 已保存 {frames/16000:.2f}s', flush=True)

    waiter = asyncio.create_task(read_stop())
    try:
        await asyncio.wait_for(asyncio.gather(stream(8091), stream(8093)), timeout=300)
    except asyncio.TimeoutError:
        stop.set()
        print('达到5分钟上限，录音已保存；请按回车结束。', flush=True)
    finally:
        stop.set()
        await waiter


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    directory = Path(args.output)
    directory.mkdir(parents=True, exist_ok=False, mode=0o700)
    input('准备好后按回车开始。程序不会播放声音，也不会修改Agent状态：')
    try:
        asyncio.run(record(directory))
    except KeyboardInterrupt:
        print('\n已中断，已写入的WAV可保留。')
    print('录音目录：', directory)
