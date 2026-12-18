"""Offline paired replay only. Never touches cameras, sound devices, or MQTT."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import time
import resource
import cv2
import numpy as np
import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'pipeline'))
from eyes_backend import load
from chick_distress_onnx import Distress
from th_audiod_core import analyze_vocalization_window


def health():
    temp = int(Path('/sys/class/thermal/thermal_zone0/temp').read_text()) / 1000
    flags = int(subprocess.check_output(['vcgencmd','get_throttled'], text=True).split('=')[1], 16)
    if temp >= 75 or flags & 15 or psutil.virtual_memory().available < 512*2**20:
        raise RuntimeError(f'guard stop: {temp=} {flags=}')
    return temp, flags


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--models', type=Path, default=Path.home()/'thermohuddle-models')
    p.add_argument('--test', type=Path, default=Path.home()/'Desktop/Thesis/training/datasets/vision/merged-chick-detect/test')
    p.add_argument('--backend', choices=['onnx','ncnn','pt'], default='ncnn')
    p.add_argument('--size', type=int, choices=[320,384,640], default=640)
    p.add_argument('--seconds', type=int, default=0, help='0: one pass; otherwise 1 Hz')
    args = p.parse_args()
    if not 0 <= args.seconds <= 259200:
        p.error('invalid duration')
    cv2.setNumThreads(1)
    files = sorted((args.test/'images').glob('*.jpg'))
    if not files:
        p.error('no test images')
    health()
    proc = psutil.Process()
    t = time.monotonic()
    vision = load(args.models/'vision_v1', args.backend, args.size)
    loaded = time.monotonic()
    audio = Distress(args.models/'audio_v1')
    started = time.monotonic()
    init = dict(vision_load_ms=(loaded-t)*1000, audio_load_ms=(started-loaded)*1000)
    rng = np.random.default_rng(88)
    cpu = time.process_time()
    psutil.cpu_percent()
    limit = args.seconds or len(files)
    skipped = 0
    index = 0
    while index < limit:
        if args.seconds:
            time.sleep(max(0, started+index-time.monotonic()))
            due = int(time.monotonic()-started)
            if due > index:
                skipped += min(due, limit)-index
                index = due
                audio.vote.reset()
                if index >= limit:
                    break
        temp, flags = health()
        path = files[index % len(files)]
        label = args.test/'labels'/(path.stem+'.txt')
        truth = len(label.read_text().strip().splitlines()) if label.is_file() else None
        img = cv2.imread(str(path))
        if img is None:
            raise ValueError('unreadable image')
        pcm = rng.normal(0,.01,16000).astype(np.float32)
        a = time.monotonic()
        prob = audio.predict(pcm)
        audio.vote.add(prob, index)
        b = time.monotonic()
        analyze_vocalization_window(pcm,16000,now=index,chicks_present=False)
        c = time.monotonic()
        result = vision.predict(img)
        end = time.monotonic()
        available = result['vision']['available']
        print(json.dumps(dict(i=index, elapsed=end-started, temp=temp, flags=flags,
            process_cpu_s=time.process_time()-cpu, system_cpu=psutil.cpu_percent(),
            rss_mib=proc.memory_info().rss/2**20, peak_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024,
            swap_mib=psutil.swap_memory().used/2**20, dropped=skipped,
            vision_ms=(end-c)*1000, audio_ms=(b-a)*1000, mfcc_ms=(c-b)*1000,
            count=result['count'] if available else None, truth=truth,
            **init), allow_nan=False), flush=True)
        init = {}
        index += 1
    if args.seconds:
        time.sleep(max(0, started+limit-time.monotonic()))
    health()


if __name__ == '__main__':
    main()
