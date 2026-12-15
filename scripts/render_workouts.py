#!/usr/bin/env python3
"""
Render 1080p MP4 workout videos (with synthesized Cadence audio) and timeline.json
directly from index.html's WORKOUT_PLAN, EXERCISE_TEMPOS, EXERCISE_HOWTO, and embedded-videos-json.
Designed for low RAM (<700 MB peak) and persistent NVMe storage.
"""

import argparse
import base64
import gc
import json
import math
import re
import subprocess
import time
import wave
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

W, H = 1920, 1080
FPS = 20
SR = 44100
INITIAL_PREP_SEC = 30
EXERCISE_TRANSITION_SEC = 60
OUTRO_SEC = 5

FONT_BOLD = "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf"
FONT_SEMI = "/usr/share/fonts/truetype/noto/NotoSans-SemiBold.ttf"
FONT_REG = "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf"
FONT_MONO = "/usr/share/fonts/truetype/noto/NotoSansMono-Bold.ttf"

# TV Studio Dark Theme
BG_RGB = (14, 17, 20)
CARD_RGB = (22, 27, 34)
BORDER_RGB = (38, 45, 56)
VIEW_BG_RGB = (11, 14, 17)
WAVE_BG_RGB = (16, 20, 25)
GRID_RGB = (34, 41, 52)
TRACK_RGB = (30, 36, 45)

INK1_RGB = (244, 246, 248)
INK2_RGB = (168, 176, 188)
INK3_RGB = (107, 114, 128)

EMERALD_RGB = (25, 169, 116)
EMERALD_SOFT_RGB = (20, 56, 44)
TERRACOTTA_RGB = (232, 113, 58)
TERRACOTTA_SOFT_RGB = (64, 34, 22)
AMBER_RGB = (245, 183, 59)
AMBER_SOFT_RGB = (62, 47, 18)
BLUE_RGB = (56, 189, 248)
BLUE_SOFT_RGB = (20, 48, 64)


def rgb_to_bgr(c):
    return (c[2], c[1], c[0])


EMERALD_BGR = rgb_to_bgr(EMERALD_RGB)
EMERALD_SOFT_BGR = rgb_to_bgr(EMERALD_SOFT_RGB)
TERRACOTTA_BGR = rgb_to_bgr(TERRACOTTA_RGB)
TERRACOTTA_SOFT_BGR = rgb_to_bgr(TERRACOTTA_SOFT_RGB)
AMBER_BGR = rgb_to_bgr(AMBER_RGB)
AMBER_SOFT_BGR = rgb_to_bgr(AMBER_SOFT_RGB)
BLUE_BGR = rgb_to_bgr(BLUE_RGB)
BLUE_SOFT_BGR = rgb_to_bgr(BLUE_SOFT_RGB)
INK1_BGR = rgb_to_bgr(INK1_RGB)
INK2_BGR = rgb_to_bgr(INK2_RGB)
GRID_BGR = rgb_to_bgr(GRID_RGB)
WAVE_BG_BGR = rgb_to_bgr(WAVE_BG_RGB)
TRACK_BGR = rgb_to_bgr(TRACK_RGB)


def load_app_data(index_html_path: Path):
    html = index_html_path.read_text(encoding="utf-8")
    lines = html.splitlines()

    def slice_block(start_prefix, end_prefix):
        s = next(i for i, l in enumerate(lines) if l.startswith(start_prefix))
        e = next(i for i, l in enumerate(lines[s + 1:], s + 1) if l.startswith(end_prefix))
        return "\n".join(lines[s:e])

    wp_js = slice_block("const WORKOUT_PLAN = [", "const MIN_PROTOCOL = {")
    et_js = slice_block("const EXERCISE_TEMPOS = {", "function getRepCycleSec")
    js_code = wp_js + "\n" + et_js + "\nconsole.log(JSON.stringify({WORKOUT_PLAN, EXERCISE_TEMPOS, EXERCISE_HOWTO}));\n"
    res = subprocess.run(["node", "-e", js_code], capture_output=True, text=True, check=True)
    data = json.loads(res.stdout)

    m = re.search(r'<script id="embedded-videos-json" type="application/json">(.*?)</script>', html, re.S)
    if not m:
        raise RuntimeError("Could not find embedded-videos-json in index.html")
    embedded_videos = json.loads(m.group(1))
    return data["WORKOUT_PLAN"], data["EXERCISE_TEMPOS"], data["EXERCISE_HOWTO"], embedded_videos


def get_exercise_mode(ex):
    if ex.get("isInterval") or ex.get("mode") == "interval":
        return "interval"
    if ex.get("mode") == "timed":
        return "timed"
    return "reps"


def get_rep_cycle_sec(anim_key, tempos):
    t = tempos.get(anim_key) or tempos["band_pull_apart"]
    return float(t.get("con", 1.5)) + float(t.get("hold", 0.5)) + float(t.get("ecc", 2.5)) + float(t.get("bot", 0.5))


def build_day_timeline(day, tempos):
    segments = []
    t = 0
    exercises = day.get("exercises", [])
    total_ex = len(exercises)

    for ex_idx, ex in enumerate(exercises):
        mode = get_exercise_mode(ex)
        prep_sec = INITIAL_PREP_SEC if ex_idx == 0 else EXERCISE_TRANSITION_SEC
        total_sets = (
            int(ex.get("rounds") or 10)
            if mode == "interval"
            else int(ex.get("sets") or (1 if mode == "timed" else 3))
        )
        reps_val = int(ex.get("reps") or 10)
        anim_key = ex.get("animKey", "band_pull_apart")

        segments.append({
            "start": t,
            "end": t + prep_sec,
            "exIdx": ex_idx,
            "exId": ex["id"],
            "setIdx": 0,
            "totalSets": total_sets,
            "phase": "prep",
            "side": "left" if (mode == "timed" and ex.get("perSide")) else None,
            "mode": mode,
            "repsVal": reps_val,
            "isTransition": ex_idx > 0,
        })
        t += prep_sec

        if mode == "timed":
            dur = int(ex.get("durationSec") or ex.get("reps") or 30)
            per_side = bool(ex.get("perSide"))
            rest_sec = int(ex.get("restSec") or 30)
            for s in range(total_sets):
                if per_side:
                    segments.append({
                        "start": t, "end": t + dur,
                        "exIdx": ex_idx, "exId": ex["id"], "setIdx": s, "totalSets": total_sets,
                        "phase": "work", "side": "left", "mode": mode, "repsVal": dur,
                    })
                    t += dur
                    segments.append({
                        "start": t, "end": t + 5,
                        "exIdx": ex_idx, "exId": ex["id"], "setIdx": s, "totalSets": total_sets,
                        "phase": "switch", "side": "switch", "mode": mode, "repsVal": dur,
                    })
                    t += 5
                    segments.append({
                        "start": t, "end": t + dur,
                        "exIdx": ex_idx, "exId": ex["id"], "setIdx": s, "totalSets": total_sets,
                        "phase": "work", "side": "right", "mode": mode, "repsVal": dur,
                    })
                    t += dur
                else:
                    segments.append({
                        "start": t, "end": t + dur,
                        "exIdx": ex_idx, "exId": ex["id"], "setIdx": s, "totalSets": total_sets,
                        "phase": "work", "side": None, "mode": mode, "repsVal": dur,
                    })
                    t += dur
                if s + 1 < total_sets:
                    segments.append({
                        "start": t, "end": t + rest_sec,
                        "exIdx": ex_idx, "exId": ex["id"], "setIdx": s, "totalSets": total_sets,
                        "phase": "rest", "side": None, "mode": mode, "repsVal": dur,
                    })
                    t += rest_sec

        elif mode == "interval":
            work_sec = int(ex.get("workSec") or 30)
            rest_sec = int(ex.get("intervalRestSec") or 30)
            for r in range(total_sets):
                segments.append({
                    "start": t, "end": t + work_sec,
                    "exIdx": ex_idx, "exId": ex["id"], "setIdx": r, "totalSets": total_sets,
                    "phase": "work", "side": None, "mode": mode, "repsVal": work_sec,
                })
                t += work_sec
                if r + 1 < total_sets:
                    segments.append({
                        "start": t, "end": t + rest_sec,
                        "exIdx": ex_idx, "exId": ex["id"], "setIdx": r, "totalSets": total_sets,
                        "phase": "rest", "side": None, "mode": mode, "repsVal": rest_sec,
                    })
                    t += rest_sec

        else:  # reps
            cycle = get_rep_cycle_sec(anim_key, tempos)
            work_sec = max(5, int(math.ceil(reps_val * cycle)))
            rest_sec = int(ex.get("restSec") or 30)
            for s in range(total_sets):
                segments.append({
                    "start": t, "end": t + work_sec,
                    "exIdx": ex_idx, "exId": ex["id"], "setIdx": s, "totalSets": total_sets,
                    "phase": "work", "side": None, "mode": mode, "repsVal": reps_val,
                })
                t += work_sec
                if s + 1 < total_sets:
                    segments.append({
                        "start": t, "end": t + rest_sec,
                        "exIdx": ex_idx, "exId": ex["id"], "setIdx": s, "totalSets": total_sets,
                        "phase": "rest", "side": None, "mode": mode, "repsVal": reps_val,
                    })
                    t += rest_sec

    segments.append({
        "start": t,
        "end": t + OUTRO_SEC,
        "exIdx": max(0, total_ex - 1),
        "exId": exercises[-1]["id"] if exercises else "",
        "setIdx": 0,
        "totalSets": 1,
        "phase": "done",
        "side": None,
        "mode": "done",
        "repsVal": 0,
    })
    t += OUTRO_SEC

    return {
        "version": 1,
        "dayId": day["id"],
        "title": day["title"],
        "duration": t,
        "videoUrl": f"./videos/{day['id']}.mp4",
        "segments": segments,
    }


def sample_curve(t_sec, p_phase, tempo):
    if p_phase == "rest":
        return 0.2 + 0.04 * math.sin(t_sec * 2.0), "rest", 0
    if p_phase == "prep":
        return 0.25, "prep", 0
    if p_phase == "switch":
        return 0.5 + 0.14 * math.sin(t_sec * 5.0), "switch", 0

    safe_t = max(0.0, t_sec)
    kind = tempo.get("kind", "wave")
    if kind == "isometric":
        breath = math.sin((safe_t / 4.0) * math.pi)
        return 0.58 + 0.16 * breath, ("hold" if breath >= 0 else "ecc"), int(safe_t // 8.0)
    if kind == "rope":
        wave = abs(math.sin(safe_t * math.pi * 2.0))
        return 0.18 + 0.7 * wave, ("con" if wave > 0.55 else "ecc"), int(safe_t * 2.0)

    con = float(tempo.get("con", 1.5))
    hold = float(tempo.get("hold", 0.5))
    ecc = float(tempo.get("ecc", 2.5))
    bot = float(tempo.get("bot", 0.5))
    cycle = con + hold + ecc + bot
    rep_idx = int(safe_t // cycle)
    u = safe_t % cycle
    if u < con:
        return 0.5 - 0.5 * math.cos(math.pi * (u / con)), "con", rep_idx
    if u < con + hold:
        return 1.0, "hold", rep_idx
    if u < con + hold + ecc:
        eu = (u - con - hold) / ecc
        return 0.5 + 0.5 * math.cos(math.pi * eu), "ecc", rep_idx
    return 0.0, "bot", rep_idx


def get_coins_in_window(t_start, t_end, max_dur, p_phase, tempo):
    if p_phase in ("rest", "switch", "prep", "done"):
        return []
    capped_end = min(t_end, max_dur)
    if capped_end < t_start:
        return []
    coins = []
    kind = tempo.get("kind", "wave")
    if kind == "isometric":
        first = max(0, math.floor((t_start - 2.0) / 4.0))
        last = math.ceil((capped_end - 2.0) / 4.0)
        for i in range(first, last + 1):
            t = 2.0 + i * 4.0
            if t_start <= t <= capped_end:
                y, _, _ = sample_curve(t, "work", tempo)
                coins.append((f"iso_{i}", t, y, i % 2 == 0, i))
        return coins
    if kind == "rope":
        first = max(0, math.floor((t_start - 0.25) / 2.0))
        last = math.ceil((capped_end - 0.25) / 2.0)
        for i in range(first, last + 1):
            t = i * 2.0 + 0.25
            if t_start <= t <= capped_end:
                y, _, _ = sample_curve(t, "work", tempo)
                coins.append((f"rope_{i}", t, y, i % 2 == 0, i))
        return coins

    con = float(tempo.get("con", 1.5))
    hold = float(tempo.get("hold", 0.5))
    ecc = float(tempo.get("ecc", 2.5))
    bot = float(tempo.get("bot", 0.5))
    cycle = con + hold + ecc + bot
    first_rep = max(0, math.floor(t_start / cycle))
    last_rep = math.ceil(capped_end / cycle)
    offsets = [(con + min(hold * 0.5, hold), True), (con + hold + ecc, False)]
    for rep in range(first_rep, last_rep + 1):
        for idx, (dt, is_gold) in enumerate(offsets):
            t = rep * cycle + dt
            if t_start <= t <= capped_end:
                y, _, _ = sample_curve(t, "work", tempo)
                coins.append((f"w_{rep}_{idx}", t, y, is_gold, rep * 2 + idx))
    return coins


# ---------------- AUDIO SYNTHESIS (SoundEngine parity) ----------------

def add_tone(buf, t_sec, freq, dur, wave_type="sine", vol=0.2):
    start = int(round(t_sec * SR))
    n = int(round((dur + 0.025) * SR))
    if start >= len(buf) or n <= 0:
        return
    end = min(len(buf), start + n)
    count = end - start
    if count <= 0:
        return
    t = np.arange(count, dtype=np.float32) / SR
    if wave_type == "triangle":
        sig = 2.0 * np.abs(2.0 * (t * freq - np.floor(t * freq + 0.5))) - 1.0
    else:
        sig = np.sin(2.0 * np.pi * freq * t)
    env = np.ones(count, dtype=np.float32)
    attack = min(count, int(0.008 * SR))
    if attack > 0:
        env[:attack] = np.linspace(0.0, 1.0, attack, dtype=np.float32)
    fade_start = max(attack, int(dur * SR))
    if fade_start < count:
        rem = count - fade_start
        env[fade_start:] = np.exp(-np.linspace(0.0, 6.0, rem, dtype=np.float32))
    buf[start:end] += sig * env * vol


def add_ramp_tone(buf, t_sec, f0, f1, dur, wave_type="sine", vol=0.1):
    start = int(round(t_sec * SR))
    n = int(round((dur + 0.025) * SR))
    if start >= len(buf) or n <= 0:
        return
    end = min(len(buf), start + n)
    count = end - start
    if count <= 0:
        return
    t = np.arange(count, dtype=np.float32) / SR
    k = min(dur, max(0.001, dur))
    ratio = f1 / max(1.0, f0)
    phase = 2.0 * np.pi * f0 * k / np.log(ratio) * (np.power(ratio, np.minimum(t, k) / k) - 1.0)
    if wave_type == "triangle":
        sig = 2.0 * np.abs(2.0 * ((phase / (2.0 * np.pi)) - np.floor((phase / (2.0 * np.pi)) + 0.5))) - 1.0
    else:
        sig = np.sin(phase)
    env = np.ones(count, dtype=np.float32)
    attack = min(count, int(0.015 * SR))
    if attack > 0:
        env[:attack] = np.linspace(0.0, 1.0, attack, dtype=np.float32)
    decay_len = count - attack
    if decay_len > 0:
        env[attack:] = np.exp(-np.linspace(0.0, 5.5, decay_len, dtype=np.float32))
    buf[start:end] += sig * env * vol


def build_day_audio(timeline, day, tempos, wav_path):
    dur_sec = timeline["duration"]
    buf = np.zeros(int((dur_sec + 1) * SR), dtype=np.float32)
    ex_by_id = {e["id"]: e for e in day["exercises"]}
    coin_notes = [523.25, 587.33, 659.25, 783.99, 880.0, 1046.5]

    for seg in timeline["segments"]:
        s0 = float(seg["start"])
        s1 = float(seg["end"])
        if s0 >= dur_sec:
            break
        seg_dur = min(s1, float(dur_sec)) - s0
        phase = seg["phase"]

        if phase == "done":
            for i, f in enumerate([523.25, 659.25, 783.99, 1046.5]):
                add_tone(buf, s0 + i * 0.09, f, 0.24, "triangle", 0.22)
            continue

        if phase == "prep" and seg.get("isTransition"):
            for i, f in enumerate([523.25, 659.25, 783.99, 1046.5, 1318.5]):
                add_tone(buf, s0 + i * 0.055, f, 0.11, "triangle", 0.16)
        elif phase == "rest":
            if seg["mode"] == "interval":
                add_tone(buf, s0, 523.25, 0.16, "sine", 0.18)
                add_tone(buf, s0 + 0.13, 392.0, 0.22, "sine", 0.16)
            else:
                add_tone(buf, s0, 523.25, 0.08, "triangle", 0.16)
                add_tone(buf, s0 + 0.06, 659.25, 0.11, "triangle", 0.16)
        elif phase == "switch":
            add_tone(buf, s0, 523.25, 0.16, "sine", 0.18)
            add_tone(buf, s0 + 0.13, 392.0, 0.22, "sine", 0.16)
        elif phase == "work":
            if seg["mode"] == "interval" or seg.get("side") == "right":
                add_tone(buf, s0, 880.0, 0.12, "triangle", 0.18)
                add_tone(buf, s0 + 0.11, 1174.66, 0.2, "triangle", 0.2)
            else:
                add_tone(buf, s0, 440.0, 0.08, "triangle", 0.16)
                add_tone(buf, s0 + 0.06, 554.37, 0.08, "triangle", 0.16)
                add_tone(buf, s0 + 0.12, 659.25, 0.14, "triangle", 0.18)

            ex = ex_by_id.get(seg["exId"])
            tempo = tempos.get(ex["animKey"] if ex else "band_pull_apart") or tempos["band_pull_apart"]
            kind = tempo.get("kind", "wave")
            if kind == "wave":
                con = float(tempo.get("con", 1.5))
                hold = float(tempo.get("hold", 0.5))
                ecc = float(tempo.get("ecc", 2.5))
                bot = float(tempo.get("bot", 0.5))
                cycle = con + hold + ecc + bot
                rep = 0
                while rep * cycle < seg_dur - 0.4:
                    rt = rep * cycle
                    if rt > 0.2:
                        add_ramp_tone(buf, s0 + rt, 330.0, 494.0, 0.12, "triangle", 0.10)
                    if rt + con < seg_dur - 0.3:
                        add_tone(buf, s0 + rt + con, 880.0, 0.12, "sine", 0.11)
                        add_tone(buf, s0 + rt + con + 0.02, 1318.5, 0.10, "sine", 0.06)
                    if rt + con + hold < seg_dur - 0.3:
                        add_ramp_tone(buf, s0 + rt + con + hold, 587.33, 392.0, 0.15, "sine", 0.09)
                    rep_end = rt + cycle
                    if rep_end < seg_dur - 0.25:
                        if (rep + 1) % 5 == 0:
                            for idx_c, fc in enumerate([523.25, 659.25, 783.99, 1046.5, 1318.5]):
                                add_tone(buf, s0 + rep_end + idx_c * 0.05, fc, 0.10, "triangle", 0.13)
                        else:
                            add_tone(buf, s0 + rep_end, 659.25, 0.08, "triangle", 0.13)
                            add_tone(buf, s0 + rep_end + 0.06, 987.77, 0.12, "triangle", 0.13)
                    rep += 1
            elif kind == "isometric":
                coins = get_coins_in_window(0.0, seg_dur - 0.2, seg_dur, "work", tempo)
                for _, ct, _, _, step in coins:
                    f = coin_notes[step % len(coin_notes)]
                    add_tone(buf, s0 + ct, f, 0.08, "sine", 0.10)
                    add_tone(buf, s0 + ct + 0.02, f * 2.0, 0.06, "sine", 0.04)
            elif kind == "rope":
                tick_t = 0.5
                step = 0
                while tick_t < seg_dur - 0.25:
                    accent = (step % 4 == 0)
                    add_tone(buf, s0 + tick_t, 920.0 if accent else 640.0, 0.035, "triangle", 0.11 if accent else 0.07)
                    tick_t += 0.5
                    step += 1

        for rem in (3, 2, 1):
            if seg_dur > rem + 0.3 and (s1 - rem) < dur_sec:
                add_tone(buf, s1 - rem, 440.0, 0.06, "sine", 0.14)

    peak = float(np.max(np.abs(buf)))
    if peak > 0.85:
        buf *= 0.85 / peak
    pcm = (np.clip(buf[: int(dur_sec * SR)], -1.0, 1.0) * 32767.0).astype(np.int16)

    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(pcm.tobytes())
    del buf, pcm
    gc.collect()


# ---------------- VIDEO DECODING & LAYOUT RENDERER ----------------

def decode_single_video(key, embedded_videos, box_w, box_h):
    """Decode one embedded demo MP4 on demand, aspect-fitted inside box_w x box_h."""
    b64 = embedded_videos.get(key)
    if not b64:
        return None
    raw = base64.b64decode(b64)
    pr = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=width,height,r_frame_rate,duration", "-of", "json", "-"],
        input=raw, capture_output=True, check=True,
    )
    info = json.loads(pr.stdout.decode())["streams"][0]
    num, den = info["r_frame_rate"].split("/")
    native_fps = float(num) / max(1.0, float(den))
    native_dur = float(info.get("duration") or 10.0)

    vf = (
        f"scale={box_w}:{box_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
        f"pad={box_w}:{box_h}:(ow-iw)/2:(oh-ih)/2:color=#0B0E11"
    )
    dec = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-vf", vf, "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"],
        input=raw, capture_output=True, check=True,
    )
    frame_bytes = box_w * box_h * 3
    n_frames = len(dec.stdout) // frame_bytes
    arr = np.frombuffer(dec.stdout[: n_frames * frame_bytes], dtype=np.uint8).reshape(n_frames, box_h, box_w, 3).copy()
    del raw, dec
    return (arr, native_fps, native_dur, n_frames)


def wrap_text(draw, text, font, max_width, max_lines=3):
    words = text.split()
    lines = []
    cur = ""
    for w in words:
        cand = (cur + " " + w).strip()
        bbox = draw.textbbox((0, 0), cand, font=font)
        if bbox[2] - bbox[0] <= max_width:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            cur = w
            if len(lines) >= max_lines:
                break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    return lines


def fmt_mmss(sec):
    s = max(0, int(sec))
    return f"{s // 60:02d}:{s % 60:02d}"


def phase_style(phase, tempo_kind):
    if phase == "prep":
        return AMBER_RGB, AMBER_SOFT_RGB, AMBER_BGR, AMBER_SOFT_BGR
    if phase == "rest":
        return BLUE_RGB, BLUE_SOFT_RGB, BLUE_BGR, BLUE_SOFT_BGR
    if phase == "switch":
        return TERRACOTTA_RGB, TERRACOTTA_SOFT_RGB, TERRACOTTA_BGR, TERRACOTTA_SOFT_BGR
    if tempo_kind == "rope":
        return TERRACOTTA_RGB, TERRACOTTA_SOFT_RGB, TERRACOTTA_BGR, TERRACOTTA_SOFT_BGR
    return EMERALD_RGB, EMERALD_SOFT_RGB, EMERALD_BGR, EMERALD_SOFT_BGR


def get_phase_label_and_cue(seg, t_rel, tempo):
    phase = seg["phase"]
    kind = tempo.get("kind", "wave")
    if phase == "prep":
        if seg.get("isTransition"):
            return "TRANSIÇÃO · 1 MIN", "Descanse e prepare o próximo exercício"
        return "PREPARE-SE", "Posicione-se · Iniciando em instantes"
    if phase == "rest":
        return "DESCANSO", "Recupere a respiração · Próxima série inicia só"
    if phase == "switch":
        return "TROCAR LADO", "Prepare o outro lado rapidamente"

    if kind == "isometric":
        _, sub_phase, _ = sample_curve(t_rel, "work", tempo)
        return ("INSPIRE" if sub_phase == "hold" else "EXPIRE"), tempo.get("isoCue", "Respire controlado mantendo a tensão")
    if kind == "rope":
        return "RITMO · 120 BPM", tempo.get("ropeCue", "Saltos baixos girando pelos punhos")

    _, sub_phase, _ = sample_curve(t_rel, "work", tempo)
    verbs = tempo.get("verbs", {"con": "MOVER", "hold": "SEGURAR", "ecc": "VOLTAR", "bot": "PREPARAR"})
    if sub_phase == "con":
        return verbs["con"], f"{verbs['con'].capitalize()} · {tempo['con']:.1f}s"
    if sub_phase == "hold":
        return verbs["hold"], f"{verbs['hold'].capitalize()} firme · {tempo['hold']:.1f}s"
    if sub_phase == "ecc":
        return verbs["ecc"], f"{verbs['ecc'].capitalize()} controlado · {tempo['ecc']:.1f}s"
    return verbs["bot"], f"{verbs['bot'].capitalize()} para a próxima repetição"


class Fonts:
    def __init__(self):
        self.brand = ImageFont.truetype(FONT_BOLD, 22)
        self.day_title = ImageFont.truetype(FONT_SEMI, 28)
        self.header_meta = ImageFont.truetype(FONT_MONO, 26)
        self.ex_counter = ImageFont.truetype(FONT_BOLD, 22)
        self.ex_title = ImageFont.truetype(FONT_BOLD, 34)
        self.equip = ImageFont.truetype(FONT_SEMI, 21)
        self.howto_label = ImageFont.truetype(FONT_BOLD, 18)
        self.howto = ImageFont.truetype(FONT_REG, 24)
        self.badge = ImageFont.truetype(FONT_BOLD, 28)
        self.timer = ImageFont.truetype(FONT_MONO, 102)
        self.sub_info = ImageFont.truetype(FONT_SEMI, 26)
        self.cue = ImageFont.truetype(FONT_SEMI, 25)
        self.footer = ImageFont.truetype(FONT_SEMI, 22)
        self.outro_title = ImageFont.truetype(FONT_BOLD, 64)
        self.outro_sub = ImageFont.truetype(FONT_SEMI, 32)
        self.outro_hint = ImageFont.truetype(FONT_REG, 28)


VID_X, VID_Y, VID_W, VID_H = 84, 278, 844, 474
WAVE_X, WAVE_Y, WAVE_W, WAVE_H = 1016, 376, 816, 404
CLOCK_X, CLOCK_Y, CLOCK_W, CLOCK_H = 1016, 152, 816, 206
CUE_X, CUE_Y, CUE_W, CUE_H = 1016, 804, 816, 114
TOP_CLK_X, TOP_CLK_Y, TOP_CLK_W, TOP_CLK_H = 1580, 26, 284, 56
PROG_X, PROG_Y, PROG_W, PROG_H = 56, 1014, 1808, 16


def build_segment_template(day, ex, next_ex, seg, total_ex, total_dur, fonts: Fonts):
    if seg["phase"] == "done":
        img = Image.new("RGB", (W, H), BG_RGB)
        d = ImageDraw.Draw(img)
        d.rounded_rectangle([260, 180, W - 260, H - 180], radius=32, fill=CARD_RGB, outline=EMERALD_RGB, width=3)
        cx, cy, r = W // 2, 340, 68
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=EMERALD_SOFT_RGB, outline=EMERALD_RGB, width=5)
        d.line([(cx - 28, cy + 2), (cx - 6, cy + 24), (cx + 32, cy - 22)], fill=EMERALD_RGB, width=10, joint="curve")
        t1 = "TREINO CONCLUÍDO!"
        b1 = d.textbbox((0, 0), t1, font=fonts.outro_title)
        d.text(((W - (b1[2] - b1[0])) // 2, 445), t1, font=fonts.outro_title, fill=INK1_RGB)
        t2 = f"{day['title']} · {fmt_mmss(total_dur - OUTRO_SEC)}"
        b2 = d.textbbox((0, 0), t2, font=fonts.outro_sub)
        d.text(((W - (b2[2] - b2[0])) // 2, 540), t2, font=fonts.outro_sub, fill=EMERALD_RGB)
        t3 = "Responda o check-in pós-treino no seu celular"
        b3 = d.textbbox((0, 0), t3, font=fonts.outro_hint)
        d.text(((W - (b3[2] - b3[0])) // 2, 625), t3, font=fonts.outro_hint, fill=INK2_RGB)
        t4 = f"+{day.get('xp', 100)} XP  ·  {total_ex} exercícios finalizados"
        b4 = d.textbbox((0, 0), t4, font=fonts.footer)
        d.text(((W - (b4[2] - b4[0])) // 2, 700), t4, font=fonts.footer, fill=INK3_RGB)
        return cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)

    img = Image.new("RGB", (W, H), BG_RGB)
    d = ImageDraw.Draw(img)

    d.rounded_rectangle([56, 30, 212, 78], radius=12, fill=EMERALD_RGB)
    b_cad = d.textbbox((0, 0), "CADENCE", font=fonts.brand)
    d.text((56 + (156 - (b_cad[2] - b_cad[0])) // 2, 41), "CADENCE", font=fonts.brand, fill=(10, 14, 12))
    d.text((236, 37), day["title"], font=fonts.day_title, fill=INK1_RGB)

    ex_pill_txt = f"EXERCÍCIO {seg['exIdx'] + 1} / {total_ex}"
    bw = d.textbbox((0, 0), ex_pill_txt, font=fonts.ex_counter)[2] + 36
    px0 = 1550 - bw
    d.rounded_rectangle([px0, 32, 1550, 76], radius=12, fill=CARD_RGB, outline=BORDER_RGB, width=2)
    d.text((px0 + 18, 41), ex_pill_txt, font=fonts.ex_counter, fill=EMERALD_RGB)

    d.line([(56, 104), (W - 56, 104)], fill=BORDER_RGB, width=2)

    d.rounded_rectangle([56, 130, 956, 938], radius=24, fill=CARD_RGB, outline=BORDER_RGB, width=2)
    title_lines = wrap_text(d, ex["name"], fonts.ex_title, 836, max_lines=2)
    ty = 154
    for ln in title_lines:
        d.text((84, ty), ln, font=fonts.ex_title, fill=INK1_RGB)
        ty += 40

    meta_y = 234 if len(title_lines) > 1 else 212
    equip_txt = f"{ex.get('equip', '')}  ·  {ex.get('targetLabel', '')}".strip(" ·")
    d.text((84, meta_y), equip_txt, font=fonts.equip, fill=INK2_RGB)

    total_sets = seg["totalSets"]
    cur_set = seg["setIdx"]
    dot_r = 8
    dot_gap = 24
    dots_w = total_sets * dot_gap
    dot_x0 = 928 - dots_w
    if total_sets <= 8:
        for si in range(total_sets):
            cx = dot_x0 + si * dot_gap + dot_r
            cy = meta_y + 13
            if si < cur_set or (seg["phase"] == "rest" and si == cur_set):
                d.ellipse([cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r], fill=EMERALD_RGB)
            elif si == cur_set:
                d.ellipse([cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r], fill=EMERALD_SOFT_RGB, outline=EMERALD_RGB, width=3)
            else:
                d.ellipse([cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r], fill=TRACK_RGB, outline=BORDER_RGB, width=2)

    d.rounded_rectangle([VID_X - 2, VID_Y - 2, VID_X + VID_W + 2, VID_Y + VID_H + 2], radius=16, fill=VIEW_BG_RGB, outline=BORDER_RGB, width=2)

    howto_txt = ex.get("howto", "") or (ex.get("cues") or [""])[0]
    d.text((84, 774), "TÉCNICA", font=fonts.howto_label, fill=EMERALD_RGB)
    h_lines = wrap_text(d, howto_txt, fonts.howto, 836, max_lines=3)
    hy = 804
    for ln in h_lines:
        d.text((84, hy), ln, font=fonts.howto, fill=INK2_RGB)
        hy += 34

    d.rounded_rectangle([984, 130, 1864, 938], radius=24, fill=CARD_RGB, outline=BORDER_RGB, width=2)
    d.rounded_rectangle([WAVE_X - 2, WAVE_Y - 2, WAVE_X + WAVE_W + 2, WAVE_Y + WAVE_H + 2], radius=18, fill=WAVE_BG_RGB, outline=BORDER_RGB, width=2)

    if next_ex:
        nxt_txt = f"A SEGUIR:  {next_ex['name']}  ({next_ex.get('sets', 1)}× {next_ex.get('targetLabel', '')})"
    else:
        nxt_txt = "ÚLTIMO EXERCÍCIO DO TREINO — DÊ O SEU MELHOR!"
    d.text((56, 972), nxt_txt, font=fonts.footer, fill=INK2_RGB)
    d.rounded_rectangle([PROG_X, PROG_Y, PROG_X + PROG_W, PROG_Y + PROG_H], radius=8, fill=TRACK_RGB)

    return cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)


def render_clock_crop(badge_txt, timer_txt, sub_txt, fg_rgb, soft_rgb, fonts: Fonts):
    img = Image.new("RGB", (CLOCK_W, CLOCK_H), CARD_RGB)
    d = ImageDraw.Draw(img)
    bb = d.textbbox((0, 0), badge_txt, font=fonts.badge)
    pw = (bb[2] - bb[0]) + 42
    d.rounded_rectangle([0, 12, pw, 68], radius=16, fill=soft_rgb, outline=fg_rgb, width=2)
    d.text((21, 22), badge_txt, font=fonts.badge, fill=fg_rgb)
    d.text((4, 98), sub_txt, font=fonts.sub_info, fill=INK2_RGB)
    tb = d.textbbox((0, 0), timer_txt, font=fonts.timer)
    tw = tb[2] - tb[0]
    d.text((CLOCK_W - tw - 8, 18), timer_txt, font=fonts.timer, fill=INK1_RGB)
    return cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)


def render_cue_crop(cue_txt, fg_rgb, fonts: Fonts):
    img = Image.new("RGB", (CUE_W, CUE_H), CARD_RGB)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 12, CUE_W, CUE_H - 12], radius=14, fill=WAVE_BG_RGB, outline=BORDER_RGB, width=1)
    d.rounded_rectangle([0, 12, 8, CUE_H - 12], radius=4, fill=fg_rgb)
    lines = wrap_text(d, cue_txt, fonts.cue, CUE_W - 48, max_lines=2)
    cy = 24 if len(lines) > 1 else 39
    for ln in lines:
        d.text((28, cy), ln, font=fonts.cue, fill=INK1_RGB)
        cy += 34
    return cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)


def render_top_clock_crop(elapsed_sec, total_sec, fonts: Fonts):
    img = Image.new("RGB", (TOP_CLK_W, TOP_CLK_H), BG_RGB)
    d = ImageDraw.Draw(img)
    txt = f"{fmt_mmss(elapsed_sec)} / {fmt_mmss(total_sec)}"
    tb = d.textbbox((0, 0), txt, font=fonts.header_meta)
    d.text((TOP_CLK_W - (tb[2] - tb[0]), 12), txt, font=fonts.header_meta, fill=INK2_RGB)
    return cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)


def draw_cadence_wave(canvas_bgr, t_rel, seg_dur, p_phase, tempo):
    w, h = WAVE_W, WAVE_H
    canvas_bgr[:] = WAVE_BG_BGR
    pad_t, pad_b = 34, 28
    usable_h = h - pad_t - pad_b

    def y_px(yn):
        return int(round(pad_t + (1.0 - yn) * usable_h))

    is_iso = tempo.get("kind") == "isometric"
    is_rope = tempo.get("kind") == "rope"

    if is_iso and p_phase == "work":
        y0, y1 = y_px(0.76), y_px(0.40)
        cv2.rectangle(canvas_bgr, (0, y0), (w, y1), (26, 40, 34), -1)
    elif not is_rope and p_phase == "work":
        cv2.rectangle(canvas_bgr, (0, pad_t - 6), (w, int(pad_t + usable_h * 0.22)), (24, 34, 30), -1)

    for frac in (0.0, 0.5, 1.0):
        ly = y_px(frac)
        for gx in range(0, w, 24):
            cv2.line(canvas_bgr, (gx, ly), (min(w - 1, gx + 12), ly), GRID_BGR, 1)

    window_sec = 4.0 if is_rope else 8.0
    pacer_x = int(w * 0.28)
    px_per_sec = w / window_sec

    cv2.line(canvas_bgr, (pacer_x, 12), (pacer_x, h - 12), (55, 65, 81), 2)

    _, _, fg_bgr, soft_bgr = phase_style(p_phase, tempo.get("kind", "wave"))
    x_min = max(0, int(pacer_x + (0.0 - t_rel) * px_per_sec))
    x_max = min(w - 1, int(pacer_x + (seg_dur - t_rel) * px_per_sec))

    if x_max > x_min + 2:
        xs = np.linspace(x_min, x_max, 90, dtype=np.float64)
        tvs = np.clip(t_rel + (xs - pacer_x) / px_per_sec, 0.0, seg_dur)
        kind = tempo.get("kind", "wave")
        if p_phase == "rest":
            yvs = 0.2 + 0.04 * np.sin(tvs * 2.0)
        elif p_phase == "prep":
            yvs = np.full_like(tvs, 0.25)
        elif p_phase == "switch":
            yvs = 0.5 + 0.14 * np.sin(tvs * 5.0)
        elif kind == "isometric":
            yvs = 0.58 + 0.16 * np.sin((tvs / 4.0) * math.pi)
        elif kind == "rope":
            yvs = 0.18 + 0.7 * np.abs(np.sin(tvs * math.pi * 2.0))
        else:
            con = float(tempo.get("con", 1.5))
            hold = float(tempo.get("hold", 0.5))
            ecc = float(tempo.get("ecc", 2.5))
            bot = float(tempo.get("bot", 0.5))
            cycle = con + hold + ecc + bot
            u = np.mod(tvs, cycle)
            yvs = np.zeros_like(u)
            m_con = u < con
            m_hold = (~m_con) & (u < con + hold)
            m_ecc = (~m_con) & (~m_hold) & (u < con + hold + ecc)
            yvs[m_con] = 0.5 - 0.5 * np.cos(math.pi * (u[m_con] / con))
            yvs[m_hold] = 1.0
            yvs[m_ecc] = 0.5 + 0.5 * np.cos(math.pi * ((u[m_ecc] - con - hold) / ecc))
        pys = np.rint(pad_t + (1.0 - yvs) * usable_h).astype(np.int32)
        pts_arr = np.column_stack((np.rint(xs).astype(np.int32), pys)).reshape(-1, 1, 2)
        cv2.polylines(canvas_bgr, [pts_arr], False, soft_bgr, 24, cv2.LINE_AA)
        cv2.polylines(canvas_bgr, [pts_arr], False, fg_bgr, 5, cv2.LINE_AA)

    x_end = int(round(pacer_x + (seg_dur - t_rel) * px_per_sec))
    if pacer_x - 8 <= x_end <= w - 4:
        for fy in range(pad_t, h - pad_b, 16):
            cv2.line(canvas_bgr, (x_end, fy), (x_end, min(h - pad_b, fy + 9)), fg_bgr, 3)

    t_min = max(0.0, t_rel - pacer_x / px_per_sec)
    t_max = min(seg_dur, t_rel + (w - pacer_x) / px_per_sec)
    coins = get_coins_in_window(t_min, t_max, seg_dur, p_phase, tempo)
    for _, ct, cy_n, is_gold, _ in coins:
        cx = int(round(pacer_x + (ct - t_rel) * px_per_sec))
        cy = y_px(cy_n)
        node_bgr = AMBER_BGR if is_gold else EMERALD_BGR
        if ct <= t_rel:
            cv2.circle(canvas_bgr, (cx, cy), 8, node_bgr, -1, cv2.LINE_AA)
        else:
            cv2.circle(canvas_bgr, (cx, cy), 10 if is_gold else 8, (244, 246, 248), -1, cv2.LINE_AA)
            cv2.circle(canvas_bgr, (cx, cy), 10 if is_gold else 8, node_bgr, 3, cv2.LINE_AA)

    cur_y, _, _ = sample_curve(t_rel, p_phase, tempo)
    orb_y = y_px(cur_y)
    cv2.circle(canvas_bgr, (pacer_x, orb_y), 14, fg_bgr, -1, cv2.LINE_AA)
    cv2.circle(canvas_bgr, (pacer_x, orb_y), 14, INK1_BGR, 3, cv2.LINE_AA)


def is_valid_mp4(path: Path):
    if not path.exists() or path.stat().st_size < 1_000_000:
        return False
    pr = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        capture_output=True, text=True,
    )
    if pr.returncode != 0:
        return False
    try:
        return float(pr.stdout.strip()) > 10.0
    except Exception:
        return False


def build_ffmpeg_encode_args(encoder: str, preset: str, threads: int):
    if encoder == "vaapi":
        return [
            "-vaapi_device", "/dev/dri/renderD128",
            "-vf", "format=nv12,hwupload",
            "-c:v", "h264_vaapi",
            "-profile:v", "high", "-level", "41",
            "-rc_mode", "VBR", "-b:v", "210k", "-maxrate", "260k", "-bufsize", "520k",
            "-g", str(FPS * 3),
        ]
    return [
        "-c:v", "libx264", "-preset", preset, "-crf", "26",
        "-rc-lookahead", "15",
        "-maxrate", "240k", "-bufsize", "480k",
        "-profile:v", "high", "-level:v", "4.1", "-pix_fmt", "yuv420p",
        "-g", str(FPS * 3), "-bf", "2", "-threads", str(threads),
    ]


def render_day_video(day, tempos, howto_map, embedded_videos, repo: Path, out_dir: Path, max_sec: float = None, encoder: str = "x264", preset: str = "superfast", threads: int = 4, out_mp4_override: Path = None):
    day_id = day["id"]
    timeline = build_day_timeline(day, tempos)
    if max_sec is not None:
        timeline["duration"] = min(timeline["duration"], int(max_sec))
    total_dur = timeline["duration"]

    exercises = []
    for ex in day["exercises"]:
        ex_copy = dict(ex)
        ex_copy["howto"] = howto_map.get(ex["animKey"], "")
        exercises.append(ex_copy)
    total_ex = len(exercises)

    out_dir.mkdir(parents=True, exist_ok=True)
    tmp_render_dir = repo / ".tmp-render"
    tmp_render_dir.mkdir(parents=True, exist_ok=True)

    mp4_path = out_mp4_override if out_mp4_override else (out_dir / f"{day_id}.mp4")
    tmp_mp4 = tmp_render_dir / f".{day_id}.tmp.mp4"
    wav_path = tmp_render_dir / f"{day_id}.wav"

    try:
        print(f"[{day_id}] Synthesizing {total_dur}s audio track...")
        build_day_audio(timeline, day, tempos, wav_path)

        fonts = Fonts()
        clock_cache = {}
        cue_cache = {}
        wave_buf = np.empty((WAVE_H, WAVE_W, 3), dtype=np.uint8)

        ffmpeg_cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "pipe:0",
            "-i", str(wav_path),
            *build_ffmpeg_encode_args(encoder, preset, threads),
            "-c:a", "aac", "-b:a", "64k", "-ac", "1", "-ar", "44100",
            "-movflags", "+faststart", "-shortest",
            str(tmp_mp4),
        ]

        t0 = time.time()
        proc = subprocess.Popen(ffmpeg_cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)

        total_frames = int(round(total_dur * FPS))
        seg_idx = 0
        segs = timeline["segments"]
        last_seg_idx = -1
        frame = None
        last_top_sec = -1
        last_clock_key = None
        last_cue_key = None
        cur_vid_key = None
        cur_vid_data = None

        for fi in range(total_frames):
            t_abs = fi / FPS
            while seg_idx + 1 < len(segs) and t_abs >= segs[seg_idx]["end"]:
                seg_idx += 1
            seg = segs[seg_idx]

            if seg_idx != last_seg_idx:
                ex_s = exercises[seg["exIdx"]]
                nxt_s = exercises[seg["exIdx"] + 1] if seg["exIdx"] + 1 < total_ex else None
                frame = build_segment_template(day, ex_s, nxt_s, seg, total_ex, total_dur, fonts)
                last_seg_idx = seg_idx
                last_top_sec = -1
                last_clock_key = None
                last_cue_key = None
                clock_cache.clear()
                cue_cache.clear()
                want_key = ex_s["animKey"] if seg["phase"] != "done" else None
                if want_key != cur_vid_key:
                    cur_vid_data = None
                    gc.collect()
                    if want_key:
                        cur_vid_data = decode_single_video(want_key, embedded_videos, VID_W, VID_H)
                    cur_vid_key = want_key

            if seg["phase"] == "done":
                proc.stdin.write(memoryview(frame))
                continue

            ex = exercises[seg["exIdx"]]
            tempo = tempos.get(ex["animKey"]) or tempos["band_pull_apart"]
            seg_dur = float(seg["end"] - seg["start"])
            t_rel = t_abs - float(seg["start"])
            rem_sec = max(0, int(math.ceil(seg["end"] - t_abs)))

            if cur_vid_data is not None:
                arr, n_fps, n_dur, n_frames = cur_vid_data
                v_idx = int(((t_abs % n_dur) * n_fps)) % n_frames
                vf = arr[v_idx]
                if seg["phase"] in ("rest", "prep", "switch"):
                    frame[VID_Y:VID_Y + VID_H, VID_X:VID_X + VID_W] = vf >> 1
                else:
                    frame[VID_Y:VID_Y + VID_H, VID_X:VID_X + VID_W] = vf

            badge_txt, cue_txt = get_phase_label_and_cue(seg, t_rel, tempo)
            fg_rgb, soft_rgb, _, _ = phase_style(seg["phase"], tempo.get("kind", "wave"))

            if seg["phase"] == "work":
                if seg["mode"] == "reps":
                    cycle = get_rep_cycle_sec(ex["animKey"], tempos)
                    rep_num = min(seg["repsVal"], int(t_rel // cycle) + 1)
                    sub_txt = f"Série {seg['setIdx'] + 1}/{seg['totalSets']}  ·  Rep {rep_num}/{seg['repsVal']}"
                elif seg["mode"] == "interval":
                    sub_txt = f"Round {seg['setIdx'] + 1} de {seg['totalSets']}"
                else:
                    side_lbl = " · Lado Esquerdo" if seg.get("side") == "left" else (" · Lado Direito" if seg.get("side") == "right" else "")
                    sub_txt = f"Série {seg['setIdx'] + 1} de {seg['totalSets']}{side_lbl}"
            elif seg["phase"] == "rest":
                sub_txt = f"Próxima: Série {seg['setIdx'] + 2} de {seg['totalSets']}"
            elif seg["phase"] == "switch":
                sub_txt = f"Série {seg['setIdx'] + 1}/{seg['totalSets']} · Lado Direito a seguir"
            else:
                sub_txt = f"Série 1 de {seg['totalSets']}"

            clk_key = (badge_txt, rem_sec, sub_txt, fg_rgb)
            if clk_key != last_clock_key:
                crop = clock_cache.get(clk_key)
                if crop is None:
                    crop = render_clock_crop(badge_txt, fmt_mmss(rem_sec), sub_txt, fg_rgb, soft_rgb, fonts)
                    if len(clock_cache) < 32:
                        clock_cache[clk_key] = crop
                frame[CLOCK_Y:CLOCK_Y + CLOCK_H, CLOCK_X:CLOCK_X + CLOCK_W] = crop
                last_clock_key = clk_key

            cue_key = (cue_txt, fg_rgb)
            if cue_key != last_cue_key:
                crop = cue_cache.get(cue_key)
                if crop is None:
                    crop = render_cue_crop(cue_txt, fg_rgb, fonts)
                    if len(cue_cache) < 16:
                        cue_cache[cue_key] = crop
                frame[CUE_Y:CUE_Y + CUE_H, CUE_X:CUE_X + CUE_W] = crop
                last_cue_key = cue_key

            draw_cadence_wave(wave_buf, t_rel, seg_dur, seg["phase"], tempo)
            frame[WAVE_Y:WAVE_Y + WAVE_H, WAVE_X:WAVE_X + WAVE_W] = wave_buf

            cur_sec = int(t_abs)
            if cur_sec != last_top_sec:
                tcrop = render_top_clock_crop(cur_sec, total_dur, fonts)
                frame[TOP_CLK_Y:TOP_CLK_Y + TOP_CLK_H, TOP_CLK_X:TOP_CLK_X + TOP_CLK_W] = tcrop
                fill_w = max(8, min(PROG_W, int(round(PROG_W * (t_abs / max(1.0, total_dur))))))
                frame[PROG_Y:PROG_Y + PROG_H, PROG_X:PROG_X + fill_w] = EMERALD_BGR
                last_top_sec = cur_sec

            proc.stdin.write(memoryview(frame))

        cur_vid_data = None
        clock_cache.clear()
        cue_cache.clear()
        gc.collect()

        proc.stdin.close()
        err = proc.stderr.read().decode()
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"ffmpeg failed for {day_id}: {err}")

        size_mb = tmp_mp4.stat().st_size / (1024 * 1024)
        if size_mb > 85.0:
            print(f"[{day_id}] File {size_mb:.1f} MB > 85 MB; re-encoding with tighter bitrate...")
            tight_mp4 = tmp_render_dir / f".{day_id}.tight.mp4"
            subprocess.run([
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(tmp_mp4),
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
                "-rc-lookahead", "15",
                "-maxrate", "185k", "-bufsize", "370k",
                "-profile:v", "high", "-level:v", "4.1", "-pix_fmt", "yuv420p",
                "-g", str(FPS * 3), "-bf", "2", "-threads", str(threads),
                "-c:a", "copy", "-movflags", "+faststart",
                str(tight_mp4),
            ], check=True)
            tight_mp4.replace(mp4_path)
            tmp_mp4.unlink(missing_ok=True)
        else:
            tmp_mp4.replace(mp4_path)

        final_mb = mp4_path.stat().st_size / (1024 * 1024)
        dt = time.time() - t0
        print(f"[{day_id}] DONE in {dt:.1f}s ({total_dur/dt:.2f}x RT) -> {mp4_path} ({final_mb:.1f} MB)")
        return timeline
    finally:
        wav_path.unlink(missing_ok=True)
        tmp_mp4.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", default=".", help="Path to cadence-treino repo root")
    parser.add_argument("--days", nargs="*", help="Subset of day IDs to render (e.g., sun mon)")
    parser.add_argument("--timeline-only", action="store_true", help="Only regenerate videos/timeline.json")
    parser.add_argument("--max-sec", type=float, default=None, help="Optional test cap in seconds")
    parser.add_argument("--encoder", choices=["x264", "vaapi"], default="x264", help="Video encoder")
    parser.add_argument("--preset", default="superfast", help="x264 preset (default: superfast)")
    parser.add_argument("--threads", type=int, default=4, help="x264 threads")
    parser.add_argument("--skip-existing", action="store_true", help="Skip days whose MP4 already exists and passes ffprobe")
    parser.add_argument("--out-mp4", default=None, help="Optional explicit output MP4 path (single-day test)")
    args = parser.parse_args()

    repo = Path(args.repo).resolve()
    workout_plan, tempos, howto_map, embedded_videos = load_app_data(repo / "index.html")
    out_dir = repo / "videos"
    out_dir.mkdir(parents=True, exist_ok=True)

    timelines = {}
    for day in workout_plan:
        timelines[day["id"]] = build_day_timeline(day, tempos)

    tl_path = out_dir / "timeline.json"
    tl_path.write_text(json.dumps(timelines, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"Wrote {tl_path} ({tl_path.stat().st_size} bytes)")

    if args.timeline_only:
        return

    target_days = set(args.days) if args.days else {d["id"] for d in workout_plan}
    override_path = Path(args.out_mp4).resolve() if args.out_mp4 else None
    for day in workout_plan:
        if day["id"] in target_days:
            out_mp4 = override_path if override_path else (out_dir / f"{day['id']}.mp4")
            if args.skip_existing and not override_path and is_valid_mp4(out_mp4):
                print(f"[{day['id']}] Skipping existing valid {out_mp4} ({out_mp4.stat().st_size/(1024*1024):.1f} MB)")
                continue
            render_day_video(
                day, tempos, howto_map, embedded_videos, repo, out_dir,
                max_sec=args.max_sec, encoder=args.encoder, preset=args.preset,
                threads=args.threads, out_mp4_override=override_path,
            )


if __name__ == "__main__":
    main()
