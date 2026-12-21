import json
import math
import os
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

from PyQt5.QtCore import Qt, QThread, pyqtSignal
from PyQt5.QtGui import QFont
from PyQt5.QtWidgets import (
    QApplication, QWidget, QGroupBox, QVBoxLayout, QHBoxLayout, QFormLayout,
    QLineEdit, QPushButton, QCheckBox, QDoubleSpinBox, QSpinBox, QLabel,
    QListWidget, QListWidgetItem, QPlainTextEdit, QProgressBar, QFileDialog,
    QMessageBox,
)

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"

VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".flv", ".wmv",
              ".m4v", ".ts", ".mpg", ".mpeg", ".3gp"}

# 自动扫描 API 工作流 JSON 时排除的无关目录
EXCLUDE_DIR_NAMES = {
    "output", "temp", "__pycache__", ".git", "node_modules", "venv", ".venv",
}

# 支持直接传入本地路径的 VHS 视频加载节点
VIDEO_LOADER_TYPES = (
    "VHS_LoadVideoFFmpegPath", "VHS_LoadVideoPath",
    "LoadVideoFFmpegPath", "LoadVideoPath",
)
SAVE_AUDIO_TYPES = ("SaveAudio", "SaveAudioAdvanced", "SaveAudioMP3", "SaveAudioOpus", "SaveAudioFLAC")

DEFAULT_CONFIG = {
    "folder": str(APP_DIR),
    "comfy_url": "http://127.0.0.1:8188",
    "api_workflow": str(APP_DIR / "MMAudio api.json"),
    "output_dir": str(APP_DIR / "output"),
    "temp_dir": str(APP_DIR / "temp"),
    "max_segment": 12.0,
    "min_segment": 8.0,
    "ffmpeg": "ffmpeg",
    "ffprobe": "ffprobe",
    "timeout": 900,
    "inject_save_audio": True,
    "clean_temp": False,
    "scale_long_edge": 0,
    "sync_duration": False,
    "resume_existing": False,
    "force_loaded_fps": 0,
    "align_audio": True,
}


# --------------------------------------------------------------------------- #
# 通用工具
# --------------------------------------------------------------------------- #
def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.is_file():
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception:
            pass
    return cfg


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def fmt_time(sec):
    if sec is None or sec <= 0:
        return "未知时长"
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:d}:{s:02d}"


def safe_stem(name):
    for ch in '<>:"/\\|?*':
        name = name.replace(ch, "_")
    return name.strip() or "video"


def run_cmd(cmd, timeout=None):
    """执行命令并返回 (returncode, stdout, stderr)，全程 Unicode 安全。"""
    try:
        kwargs = dict(
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        p = subprocess.run([str(c) for c in cmd], **kwargs)
        return p.returncode, p.stdout or "", p.stderr or ""
    except subprocess.TimeoutExpired:
        return -1, "", "命令超时"
    except FileNotFoundError:
        return -1, "", f"找不到可执行文件: {cmd[0]}"


def probe_duration(ffprobe, path):
    code, out, _ = run_cmd([
        ffprobe, "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ], timeout=60)
    if code == 0:
        try:
            return float(out.strip().splitlines()[0])
        except (ValueError, IndexError):
            pass
    return None


class StopRequested(Exception):
    pass


# --------------------------------------------------------------------------- #
# ComfyUI HTTP 客户端（仅用标准库）
# --------------------------------------------------------------------------- #
class ComfyClient:
    def __init__(self, base_url, timeout=30):
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self.client_id = uuid.uuid4().hex

    def _url(self, route):
        return self.base + route

    def check_server(self):
        with urllib.request.urlopen(self._url("/system_stats"), timeout=6) as r:
            if r.status != 200:
                raise RuntimeError("ComfyUI 返回异常状态码 " + str(r.status))
        return True

    def post_prompt(self, workflow):
        body = json.dumps(
            {"prompt": workflow, "client_id": self.client_id},
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            self._url("/prompt"), data=body,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                result = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")
            raise RuntimeError("提交工作流失败: " + detail[:1500])
        node_errors = result.get("node_errors") or {}
        if node_errors:
            raise RuntimeError("工作流节点错误: " + json.dumps(node_errors, ensure_ascii=False)[:1500])
        if not result.get("prompt_id"):
            raise RuntimeError("ComfyUI 未返回 prompt_id: " + str(result)[:500])
        return result["prompt_id"]

    def get_history(self, prompt_id):
        with urllib.request.urlopen(
            self._url("/history/" + urllib.parse.quote(prompt_id)),
            timeout=self.timeout,
        ) as r:
            return json.loads(r.read().decode("utf-8"))

    def view_file(self, filename, subfolder="", type_="output"):
        qs = urllib.parse.urlencode({
            "filename": filename, "subfolder": subfolder or "", "type": type_ or "output",
        })
        with urllib.request.urlopen(self._url("/view") + "?" + qs, timeout=120) as r:
            return r.read()

    def wait_result(self, prompt_id, timeout, stop_evt, log):
        """轮询直到执行结束，返回 outputs 字典。"""
        deadline = time.time() + timeout
        last_progress = 0.0
        while time.time() < deadline:
            if stop_evt.is_set():
                raise StopRequested()
            try:
                history = self.get_history(prompt_id)
            except Exception as exc:
                log("  查询执行状态失败（将重试）: " + str(exc)[:200])
                time.sleep(2)
                continue

            item = history.get(prompt_id)
            if item:
                status = item.get("status", {})
                messages = status.get("messages", []) or []
                for msg in messages:
                    try:
                        if msg[0] == "progress":
                            info = msg[1]
                            val, mx = info.get("value", 0), info.get("max", 1)
                            ratio = val / max(mx, 1)
                            if ratio - last_progress >= 0.25:
                                log(f"  节点进度: {int(ratio * 100)}%")
                                last_progress = ratio
                        elif msg[0] == "execution_error":
                            info = msg[1]
                            raise RuntimeError(
                                "ComfyUI 执行错误: " + str(info.get("exception_message", info))[:600]
                            )
                    except (IndexError, TypeError, KeyError):
                        continue

                if status.get("status_str") == "error":
                    raise RuntimeError("ComfyUI 执行失败: " + str(messages)[:800])
                if status.get("completed"):
                    return item.get("outputs", {}) or {}

            time.sleep(1.0)
        raise TimeoutError(f"等待 ComfyUI 结果超时（{timeout} 秒）")


# --------------------------------------------------------------------------- #
# 工作流处理
# --------------------------------------------------------------------------- #
def validate_api_workflow(wf):
    if not isinstance(wf, dict) or not wf:
        raise RuntimeError("API 工作流不是有效的节点字典")
    for nid, node in wf.items():
        if not isinstance(node, dict) or "class_type" not in node:
            raise RuntimeError(f"API 工作流节点 {nid} 缺少 class_type")
    return True


def find_api_workflow_files(*dirs):
    """在给定目录中查找文件名包含 'api' 的 JSON 文件（按路径去重，按名称排序）。

    每个目录内先扫顶层，再递归子目录（跳过输出/缓存等无关目录）；
    目录顺序即优先级，APP_DIR 放前面以保证本地工作流优先。
    """
    candidates = []
    seen = set()
    for d in dirs:
        if not d:
            continue
        p = Path(d).expanduser()
        if not p.is_dir():
            continue
        local = []
        # 顶层优先
        for jf in p.glob("*.json"):
            if "api" in jf.stem.lower():
                local.append(jf)
        # 递归子目录（排除输出/缓存/虚拟环境等）
        for root, dirnames, filenames in os.walk(p):
            dirnames[:] = [
                dn for dn in dirnames
                if dn not in EXCLUDE_DIR_NAMES and not dn.startswith(".")
            ]
            if Path(root) == p:
                continue
            for fn in filenames:
                if fn.lower().endswith(".json") and "api" in Path(fn).stem.lower():
                    local.append(Path(root) / fn)
        local.sort(key=lambda x: (x.name.lower(), str(x).lower()))
        for jf in local:
            key = str(jf.resolve()).lower()
            if key not in seen:
                seen.add(key)
                candidates.append(jf)
    return candidates


def is_valid_api_workflow_file(path):
    """轻量校验：文件是否是可用的 API 工作流节点字典。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        validate_api_workflow(data)
        return True
    except Exception:
        return False


def auto_detect_api_workflow(cfg):
    """自动检测并返回一个 API 工作流 JSON 路径字符串。

    优先级：
      1. 配置中已存在且有效的路径（尊重用户此前的显式选择）；
      2. 扫描候选中能通过 API 工作流校验的；
      3. 其余候选中的第一个。
    返回 (path_str, candidates, reason)。
    """
    candidates = find_api_workflow_files(APP_DIR, cfg.get("folder", ""))
    configured = str(cfg.get("api_workflow", "") or "").strip()

    if configured and Path(configured).is_file() and is_valid_api_workflow_file(configured):
        return configured, candidates, "沿用已配置的工作流"

    valid = [c for c in candidates if is_valid_api_workflow_file(c)]
    if valid:
        chosen = valid[0]
        return str(chosen), candidates, f"自动选中（校验通过）: {chosen.name}"

    if candidates:
        chosen = candidates[0]
        return str(chosen), candidates, f"自动选中（未通过严格校验）: {chosen.name}"

    return "", candidates, "未找到带 api 字样的 JSON 文件"


def prepare_workflow(base_wf, segment_path, inject_save_audio=True,
                     seg_duration=None, sync_duration=False, force_fps=0):
    """复制工作流，替换视频路径，并可选注入 SaveAudio 以便直接取音频。

    force_fps > 0 时把视频加载节点与插值节点的源帧率统一为该值，
    避免 16fps 加载却按 25fps 换算导致 MMAudio 生成音频过短。
    """
    wf = json.loads(json.dumps(base_wf, ensure_ascii=False))  # 深拷贝
    loader_ids = [
        nid for nid, node in wf.items()
        if node.get("class_type") in VIDEO_LOADER_TYPES
        and isinstance(node.get("inputs"), dict)
        and "video" in node["inputs"]
    ]
    if not loader_ids:
        types = sorted({n.get("class_type") for n in wf.values()})
        raise RuntimeError(
            "API 工作流中找不到视频路径加载节点。当前节点类型: " + ", ".join(map(str, types))
        )
    # 优先使用 FFmpeg 版本
    loader_id = next(
        (i for i in loader_ids if wf[i]["class_type"] in
         ("VHS_LoadVideoFFmpegPath", "LoadVideoFFmpegPath")),
        loader_ids[0],
    )
    wf[loader_id]["inputs"]["video"] = str(segment_path)

    # 统一加载帧率：force_rate=16 + RIFE 25->25 会让 MMAudio 把视频时长误算成 16/25
    if force_fps and int(force_fps) > 0:
        fps = int(force_fps)
        wf[loader_id]["inputs"]["force_rate"] = fps
        for node in wf.values():
            ct = node.get("class_type", "")
            if "RIFE" in ct and isinstance(node.get("inputs"), dict):
                if "source_fps" in node["inputs"]:
                    node["inputs"]["source_fps"] = fps

    # 若工作流未把 duration 链接到视频信息节点，可强制同步为片段实际时长
    if sync_duration and seg_duration:
        for node in wf.values():
            if node.get("class_type") == "MMAudioSampler":
                node["inputs"]["duration"] = round(float(seg_duration), 2)

    if inject_save_audio:
        # 已经存在音频保存节点时不重复注入
        existing = any(n.get("class_type") in SAVE_AUDIO_TYPES for n in wf.values())
        if not existing:
            sampler_ids = [
                nid for nid, node in wf.items()
                if node.get("class_type") == "MMAudioSampler"
            ]
            if not sampler_ids:
                raise RuntimeError("API 工作流中找不到 MMAudioSampler 节点")
            for sid in sampler_ids:
                save_id = f"__mmaudio_batch_audio_{sid}"
                wf[save_id] = {
                    "class_type": "SaveAudio",
                    "inputs": {
                        "audio": [str(sid), 0],
                        "filename_prefix": "MmaudioBath/audio",
                    },
                }
    return wf


def find_output_media(outputs, client, workdir, index):
    """从 ComfyUI 输出中定位音频文件；没有直接音频时退回视频文件。"""
    for _nid, node_out in outputs.items():
        if not isinstance(node_out, dict):
            continue
        arr = node_out.get("audio")
        if isinstance(arr, list) and arr and isinstance(arr[0], dict) and "filename" in arr[0]:
            info = arr[0]
            data = client.view_file(info["filename"], info.get("subfolder", ""), info.get("type", "output"))
            ext = Path(info["filename"]).suffix or ".flac"
            target = workdir / f"_received_{index}{ext}"
            target.write_bytes(data)
            return target

    candidates = []
    def walk(x):
        if isinstance(x, dict):
            if "filename" in x:
                candidates.append(x)
            else:
                for v in x.values():
                    walk(v)
        elif isinstance(x, (list, tuple)):
            for v in x:
                walk(v)
        elif isinstance(x, str) and x.lower().endswith(
            (".mp4", ".webm", ".mkv", ".mov", ".wav", ".flac", ".mp3", ".m4a")
        ):
            candidates.append(x)

    for _nid, node_out in outputs.items():
        for key in ("Filenames", "gifs", "videos", "audio"):
            if isinstance(node_out, dict) and key in node_out:
                walk(node_out[key])

    # VHS 的 Filenames 列表中最后一个才是带音频的成品，倒序优先取
    for cand in reversed(candidates):
        if isinstance(cand, dict):
            try:
                data = client.view_file(
                    cand["filename"], cand.get("subfolder", ""), cand.get("type", "temp")
                )
            except Exception:
                continue
            ext = Path(cand["filename"]).suffix or ".mp4"
            target = workdir / f"_received_{index}{ext}"
            target.write_bytes(data)
            return target
        if os.path.isfile(cand):
            return Path(cand)
    raise RuntimeError("未能从 ComfyUI 输出中找到音频或视频文件，输出内容: " + str(outputs)[:600])


def normalize_audio(ffmpeg, source, target_wav):
    code, _out, err = run_cmd([
        ffmpeg, "-y", "-i", str(source), "-vn",
        "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le", str(target_wav),
    ], timeout=300)
    if code != 0:
        raise RuntimeError("音频转码失败: " + err[-600:])


def atempo_chain(ratio):
    """把任意倍率拆成 atempo 允许的 0.5~2.0 区间因子链（不改变音高）。"""
    r = float(ratio)
    factors = []
    while r < 0.5 - 1e-6:
        factors.append(0.5)
        r /= 0.5
    while r > 2.0 + 1e-6:
        factors.append(2.0)
        r /= 2.0
    factors.append(max(0.5, min(2.0, r)))
    return ",".join(f"atempo={f:.6f}" for f in factors)


def align_audio_to(ffmpeg, ffprobe, source, target_dur, workdir, tag):
    """把音频时长精确对齐到目标时长，误差 > 0.05s 时用 atempo 变速（保音高）。

    返回实际使用的 wav 路径（可能需要时新建了对齐副本）。
    """
    actual = probe_duration(ffprobe, source)
    if not actual or actual <= 0:
        return source
    if abs(actual - target_dur) < 0.05:
        return source
    ratio = actual / target_dur
    if not (0.02 < ratio < 50):
        return source
    out = workdir / f"_aligned_{tag}.wav"
    # apad + atrim 保证输出时长精确等于目标（atempo 本身有采样级舍入误差）
    af = f"{atempo_chain(ratio)},apad,atrim=duration={target_dur:.6f}"
    code, _o, err = run_cmd([
        ffmpeg, "-y", "-i", str(source),
        "-af", af,
        "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le", str(out),
    ], timeout=300)
    if code != 0:
        raise RuntimeError("音频时长对齐失败: " + err[-600:])
    return out


def concat_wavs(ffmpeg, wavs, target_wav, workdir):
    list_file = workdir / "concat_list.txt"
    lines = []
    for w in wavs:
        p = str(w).replace("\\", "/").replace("'", "'\\''")
        lines.append(f"file '{p}'")
    list_file.write_text("\n".join(lines), encoding="utf-8")
    code, _out, err = run_cmd([
        ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(list_file),
        "-c", "copy", str(target_wav),
    ], timeout=600)
    if code != 0:
        raise RuntimeError("音频拼接失败: " + err[-600:])


def mux_video(ffmpeg, video, audio_wav, target):
    code, _out, err = run_cmd([
        ffmpeg, "-y", "-i", str(video), "-i", str(audio_wav),
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
        # apad 在音频偏短时补静音，-shortest 此时以视频为准，保证原视频不被截断
        "-af", "apad", "-shortest", "-movflags", "+faststart", str(target),
    ], timeout=1200)
    if code != 0:
        raise RuntimeError("音视频合成失败: " + err[-600:])


def get_keyframes(ffprobe, video):
    """返回视频关键帧时间戳列表（含 0）。"""
    code, out, err = run_cmd([
        ffprobe, "-v", "error", "-select_streams", "v:0",
        "-skip_frame", "nokey", "-show_entries", "frame=pts_time",
        "-of", "csv=p=0", str(video),
    ], timeout=300)
    if code != 0:
        raise RuntimeError("关键帧检测失败: " + err[-500:])
    kfs = []
    for line in out.splitlines():
        for tok in line.strip().split(","):
            try:
                t = float(tok)
                if t >= 0:
                    kfs.append(t)
                break
            except ValueError:
                continue
    return sorted(set(kfs))


def plan_segments(kfs, duration, min_seg, max_seg):
    """
    方案 A：宁可略短，绝不超长。
    在不超过 max_seg 的关键帧中选最远切点；短于 min_seg 但 >= soft_min 也接受。
    返回 [(start, end, seg_duration), ...]
    """
    anchors = sorted(set([0.0] + [k for k in kfs if 0 < k < duration]))
    segs = []
    start = 0.0
    i = 0
    eps = 0.05
    soft_min = min(min_seg - 2.0, 6.0)

    while i < len(anchors) and start < duration - eps:
        rest = anchors[i + 1:]
        if not rest:
            break
        within = [k for k in rest if k - start <= max_seg + eps]
        if not within:
            end = rest[0]  # 关键帧极稀疏，只能取最近的（仍会偏长）
        else:
            valid = [k for k in within if k - start >= soft_min - eps]
            end = valid[-1] if valid else within[-1]
        if end <= start + eps:
            end = min(start + soft_min, duration)

        segs.append((start, end, end - start))
        start = end
        while i < len(anchors) and anchors[i] < end - eps:
            i += 1

    # 补齐尾部关键帧之后的部分
    if start < duration - eps:
        segs.append((start, duration, duration - start))

    # 尾部过短则并回上一段（仅在合并后不超上限时）
    if len(segs) >= 2:
        p, c = segs[-2], segs[-1]
        if c[2] < soft_min and (c[1] - p[0]) <= max_seg + eps:
            segs[-2] = (p[0], c[1], c[1] - p[0])
            segs.pop()
    return segs


def split_video(ffmpeg, ffprobe, video, workdir, min_seg, max_seg, scale_long_edge):
    """
    按关键帧切片（无损 -c:v copy），切点落在场景切换点以减少配音衔接突兀。
    返回 [(路径, 实际时长), ...]
    """
    duration = probe_duration(ffprobe, video)
    if not duration or duration <= 0:
        raise RuntimeError("无法读取视频时长: " + str(video))

    kfs = get_keyframes(ffprobe, video)
    if len(kfs) < 2:
        raise RuntimeError("关键帧不足，无法按关键帧切分: " + str(video))
    plan = plan_segments(kfs, duration, min_seg, max_seg)

    workdir.mkdir(parents=True, exist_ok=True)
    vf = None
    if scale_long_edge and scale_long_edge > 0:
        vf = (
            f"scale='if(gt(iw,ih),{scale_long_edge},-2)':"
            f"'if(gt(iw,ih),-2,{scale_long_edge})'"
        )
    segments = []
    for i, (start, end, seg_dur) in enumerate(plan):
        out = workdir / f"seg_{i:04d}.mp4"
        cmd = [
            ffmpeg, "-y", "-ss", f"{start:.3f}", "-i", str(video),
            # 必须给切片保留一条音轨：VHS_LoadVideo 的 audio 输出即使未连接，
            # 缓存清理时仍会读取它；无音轨会触发 "Output file does not contain any stream"
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
            "-t", f"{seg_dur:.3f}", "-map", "0:v:0", "-map", "1:a:0",
        ]
        if vf:
            # 缩放必须重编码（copy 模式无法加 -vf）
            cmd += [
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                "-pix_fmt", "yuv420p", "-vf", vf,
                "-c:a", "aac", "-b:a", "64k", "-shortest",
            ]
        else:
            # 无损拷贝：切点即关键帧，速度极快、零画质损失
            cmd += ["-c:v", "copy", "-c:a", "aac", "-b:a", "64k", "-shortest"]
        cmd += ["-movflags", "+faststart", str(out)]

        code, _o, err = run_cmd(cmd, timeout=900)
        if code != 0:
            raise RuntimeError(f"切片 {i + 1}/{len(plan)} 失败: " + err[-600:])
        actual = probe_duration(ffprobe, out) or seg_dur
        segments.append((out, actual))
    return segments


# --------------------------------------------------------------------------- #
# 后台工作线程
# --------------------------------------------------------------------------- #
class ScanWorker(QThread):
    info = pyqtSignal(int, str)

    def __init__(self, files, ffprobe):
        super().__init__()
        self.files = files
        self.ffprobe = ffprobe

    def run(self):
        for i, p in enumerate(self.files):
            try:
                d = probe_duration(self.ffprobe, p)
                size = p.stat().st_size / (1024 * 1024)
                self.info.emit(i, f"{p.name}   ({fmt_time(d)}, {size:.1f} MB)")
            except Exception:
                self.info.emit(i, p.name)


class BatchWorker(QThread):
    log_sig = pyqtSignal(str)
    progress_sig = pyqtSignal(int, int)
    status_sig = pyqtSignal(str)
    done_sig = pyqtSignal(bool, str)

    def __init__(self, videos, cfg):
        super().__init__()
        self.videos = videos
        self.cfg = cfg
        self.stop_evt = threading.Event()
        self.total_segments = 0
        self.done_segments = 0

    def stop(self):
        self.stop_evt.set()

    def log(self, text):
        self.log_sig.emit(f"[{datetime.now():%H:%M:%S}] {text}")

    def _check(self):
        if self.stop_evt.is_set():
            raise StopRequested()

    def run(self):
        try:
            cfg = self.cfg
            ffmpeg = cfg["ffmpeg"]
            ffprobe = cfg["ffprobe"]
            timeout = int(cfg["timeout"])
            max_seg = float(cfg["max_segment"])
            min_seg = float(cfg.get("min_segment", 8.0))
            inject = bool(cfg["inject_save_audio"])
            scale = int(cfg.get("scale_long_edge", 0) or 0)
            sync_duration = bool(cfg.get("sync_duration", False))
            resume = bool(cfg.get("resume_existing", False))
            force_fps = int(cfg.get("force_loaded_fps", 0) or 0)
            align = bool(cfg.get("align_audio", True))

            self.log("检查 ffmpeg / ffprobe ...")
            for exe in (ffmpeg, ffprobe):
                code, _o, err = run_cmd([exe, "-version"], timeout=20)
                if code != 0:
                    raise RuntimeError("无法执行 " + exe + ": " + err[:200])

            client = ComfyClient(cfg["comfy_url"], timeout=30)
            self.log("连接 ComfyUI: " + cfg["comfy_url"])
            client.check_server()

            api_path = Path(cfg["api_workflow"])
            if not api_path.is_file():
                raise RuntimeError("API 工作流文件不存在: " + str(api_path))
            with open(api_path, "r", encoding="utf-8") as f:
                base_wf = json.load(f)
            validate_api_workflow(base_wf)
            self.log("API 工作流已加载，节点数: " + str(len(base_wf)))

            output_dir = Path(cfg["output_dir"])
            temp_dir = Path(cfg["temp_dir"])
            output_dir.mkdir(parents=True, exist_ok=True)
            temp_dir.mkdir(parents=True, exist_ok=True)

            # 预估总片段数（按关键帧规划，与实际切割一致）
            for v in self.videos:
                d = probe_duration(ffprobe, v) or 0.0
                if d > 0:
                    try:
                        kfs = get_keyframes(ffprobe, v)
                        self.total_segments += max(1, len(plan_segments(kfs, d, min_seg, max_seg)))
                    except Exception:
                        self.total_segments += max(1, math.ceil(d / max_seg))
                else:
                    self.total_segments += 1
            self.progress_sig.emit(0, max(self.total_segments, 1))

            for vi, video in enumerate(self.videos):
                self._check()
                self.status_sig.emit(f"正在处理 {vi + 1}/{len(self.videos)}: {video.name}")
                self.log(f"===== 视频 [{vi + 1}/{len(self.videos)}] {video.name} =====")

                workdir = temp_dir / safe_stem(video.stem)
                segments = split_video(ffmpeg, ffprobe, video, workdir, min_seg, max_seg, scale)
                seg_durs = [dur for _p, dur in segments]
                self.log(
                    f"按关键帧切分为 {len(segments)} 段（上限 {max_seg:g}s，"
                    f"实际 {min(seg_durs):.2f}~{max(seg_durs):.2f}s，无损拷贝）"
                )
                audio_segs = []

                for si, (seg_path, seg_dur) in enumerate(segments):
                    self._check()
                    self.status_sig.emit(
                        f"{video.name} - 片段 {si + 1}/{len(segments)} ({seg_dur:.2f}s)"
                    )
                    self.log(f"  片段 {si + 1}/{len(segments)}: {seg_path.name} ({seg_dur:.2f}s)")

                    wav = workdir / f"audio_{si:04d}.wav"
                    if resume and wav.is_file() and wav.stat().st_size > 0:
                        self.log(f"  片段 {si + 1} 复用已有音频（断点续跑）")
                    else:
                        wf = prepare_workflow(
                            base_wf, seg_path, inject, seg_dur, sync_duration, force_fps
                        )
                        prompt_id = client.post_prompt(wf)
                        outputs = client.wait_result(prompt_id, timeout, self.stop_evt, self.log)

                        received = find_output_media(outputs, client, workdir, si)
                        normalize_audio(ffmpeg, received, wav)

                    if align:
                        wav = align_audio_to(ffmpeg, ffprobe, wav, seg_dur, workdir, si)
                    audio_segs.append(wav)
                    self.done_segments += 1
                    self.progress_sig.emit(self.done_segments, max(self.total_segments, 1))
                    self.log(f"  片段 {si + 1} 音频已收集")

                merged_wav = workdir / "merged_audio.wav"
                self.log("拼接全部音频片段 ...")
                concat_wavs(ffmpeg, audio_segs, merged_wav, workdir)

                out_video = output_dir / f"{safe_stem(video.stem)}_mmaudio.mp4"
                self.log("与原视频合成: " + out_video.name)
                mux_video(ffmpeg, video, merged_wav, out_video)
                self.log("完成 -> " + str(out_video))

                if cfg.get("clean_temp"):
                    for p in list(workdir.glob("seg_*.mp4")) + list(workdir.glob("audio_*.wav")) \
                            + list(workdir.glob("_received_*")) + [merged_wav, workdir / "concat_list.txt"]:
                        try:
                            if p.exists():
                                p.unlink()
                        except OSError:
                            pass

            self.progress_sig.emit(max(self.total_segments, 1), max(self.total_segments, 1))
            self.done_sig.emit(True, f"全部完成！共处理 {len(self.videos)} 个视频，输出目录: {output_dir}")

        except StopRequested:
            self.log("用户中止，已停止批量处理。")
            self.done_sig.emit(False, "已停止")
        except Exception as exc:
            detail = str(exc) + "\n" + traceback.format_exc(limit=4)
            self.log("错误: " + detail)
            self.done_sig.emit(False, detail[:1500])


# --------------------------------------------------------------------------- #
# GUI
# --------------------------------------------------------------------------- #
class MainWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.cfg = load_config()
        self.worker = None
        self.scan_worker = None
        self.setWindowTitle("MmaudioBath - 长视频批量配音 (≤8s 分段)")
        self.resize(980, 760)
        self._init_ui()
        self._apply_config()
        self.auto_select_api()
        self.scan_videos()

    def _init_ui(self):
        root = QVBoxLayout(self)

        # ---- 视频来源 ----
        g1 = QGroupBox("① 视频来源（自动识别该文件夹下的视频）")
        f1 = QFormLayout()
        row = QHBoxLayout()
        self.le_folder = QLineEdit()
        self.btn_folder = QPushButton("浏览...")
        self.btn_folder.clicked.connect(lambda: self._pick_dir(self.le_folder))
        self.btn_refresh = QPushButton("刷新列表")
        self.btn_refresh.clicked.connect(self.scan_videos)
        row.addWidget(self.le_folder, 1)
        row.addWidget(self.btn_folder)
        row.addWidget(self.btn_refresh)
        f1.addRow("视频目录:", row)
        self.list_videos = QListWidget()
        self.list_videos.setSelectionMode(QListWidget.NoSelection)
        f1.addRow(self.list_videos)
        row2 = QHBoxLayout()
        b_all = QPushButton("全选")
        b_none = QPushButton("全不选")
        b_all.clicked.connect(lambda: self._check_all(True))
        b_none.clicked.connect(lambda: self._check_all(False))
        row2.addWidget(b_all)
        row2.addWidget(b_none)
        row2.addStretch(1)
        f1.addRow(row2)
        g1.setLayout(f1)
        root.addWidget(g1, 3)

        # ---- 处理设置 ----
        g2 = QGroupBox("② ComfyUI 与处理参数")
        f2 = QFormLayout()
        row = QHBoxLayout()
        self.le_comfy = QLineEdit()
        self.btn_test = QPushButton("测试连接")
        self.btn_test.clicked.connect(self.test_connection)
        row.addWidget(self.le_comfy, 1)
        row.addWidget(self.btn_test)
        f2.addRow("ComfyUI 地址:", row)

        row = QHBoxLayout()
        self.le_api = QLineEdit()
        self.btn_auto_api = QPushButton("自动检测")
        self.btn_auto_api.setToolTip("扫描程序目录与视频目录中文件名含 api 的 JSON 并自动选中")
        self.btn_auto_api.clicked.connect(self.auto_select_api)
        self.btn_api = QPushButton("选择 API 工作流...")
        self.btn_api.clicked.connect(self._pick_api)
        row.addWidget(self.le_api, 1)
        row.addWidget(self.btn_auto_api)
        row.addWidget(self.btn_api)
        f2.addRow("API 工作流 JSON:", row)

        row = QHBoxLayout()
        self.le_out = QLineEdit()
        self.btn_out = QPushButton("浏览...")
        self.btn_out.clicked.connect(lambda: self._pick_dir(self.le_out))
        row.addWidget(self.le_out, 1)
        row.addWidget(self.btn_out)
        f2.addRow("输出目录:", row)

        row = QHBoxLayout()
        self.sp_seg_min = QDoubleSpinBox()
        self.sp_seg_min.setRange(3.0, 20.0)
        self.sp_seg_min.setSingleStep(0.5)
        self.sp_seg_min.setSuffix(" 秒")
        self.sp_seg = QDoubleSpinBox()
        self.sp_seg.setRange(4.0, 30.0)
        self.sp_seg.setSingleStep(0.5)
        self.sp_seg.setSuffix(" 秒")
        self.sp_timeout = QSpinBox()
        self.sp_timeout.setRange(60, 7200)
        self.sp_timeout.setSuffix(" 秒/段")
        row.addWidget(self.sp_seg_min)
        row.addWidget(QLabel(" ~ "))
        row.addWidget(self.sp_seg)
        row.addWidget(QLabel("   超时:"))
        row.addWidget(self.sp_timeout)
        row.addStretch(1)
        f2.addRow("单段时长(关键帧切分):", row)

        row = QHBoxLayout()
        self.le_ffmpeg = QLineEdit()
        self.le_ffprobe = QLineEdit()
        row.addWidget(QLabel("ffmpeg:"))
        row.addWidget(self.le_ffmpeg, 1)
        row.addWidget(QLabel("ffprobe:"))
        row.addWidget(self.le_ffprobe, 1)
        f2.addRow(row)

        row = QHBoxLayout()
        self.sp_scale = QSpinBox()
        self.sp_scale.setRange(0, 4096)
        self.sp_scale.setSingleStep(64)
        self.sp_scale.setSuffix(" px (0=原始)")
        row.addWidget(self.sp_scale)
        row.addStretch(1)
        f2.addRow("切片最长边(可选加速):", row)

        row = QHBoxLayout()
        self.sp_fps = QSpinBox()
        self.sp_fps.setRange(0, 60)
        self.sp_fps.setSuffix(" fps (0=不改)")
        self.chk_align = QCheckBox("自动对齐每段音频时长（推荐，防止音画不同步）")
        row.addWidget(self.sp_fps)
        row.addWidget(self.chk_align)
        row.addStretch(1)
        f2.addRow("加载到 MMAudio 的帧率:", row)

        self.chk_inject = QCheckBox("注入 SaveAudio 节点，直接取回音频（推荐；关闭则从合成视频中提取）")
        self.chk_sync = QCheckBox("强制同步生成时长为片段时长（仅当工作流未自动链接 duration 时勾选）")
        self.chk_resume = QCheckBox("断点续跑：复用已生成的片段音频（修改提示词/工作流后请关闭）")
        self.chk_clean = QCheckBox("完成后清理本次生成的临时切片与音频片段")
        f2.addRow(self.chk_inject)
        f2.addRow(self.chk_sync)
        f2.addRow(self.chk_resume)
        f2.addRow(self.chk_clean)
        g2.setLayout(f2)
        root.addWidget(g2, 3)

        # ---- 操作 ----
        g3 = QGroupBox("③ 开始批处理")
        v3 = QVBoxLayout()
        row = QHBoxLayout()
        self.btn_start = QPushButton("开始批处理")
        self.btn_start.setStyleSheet("font-weight:bold; padding:6px;")
        self.btn_start.clicked.connect(self.start_batch)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self.stop_batch)
        row.addWidget(self.btn_start, 2)
        row.addWidget(self.btn_stop, 1)
        v3.addLayout(row)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1)
        self.bar.setValue(0)
        v3.addWidget(self.bar)
        self.lb_status = QLabel("就绪")
        v3.addWidget(self.lb_status)
        g3.setLayout(v3)
        root.addWidget(g3, 1)

        # ---- 日志 ----
        g4 = QGroupBox("运行日志")
        v4 = QVBoxLayout()
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(3000)
        self.log_view.setFont(QFont("Consolas", 9))
        v4.addWidget(self.log_view)
        g4.setLayout(v4)
        root.addWidget(g4, 3)

    def _apply_config(self):
        c = self.cfg
        self.le_folder.setText(c.get("folder", ""))
        self.le_comfy.setText(c.get("comfy_url", ""))
        self.le_api.setText(c.get("api_workflow", ""))
        self.le_out.setText(c.get("output_dir", ""))
        self.le_ffmpeg.setText(c.get("ffmpeg", ""))
        self.le_ffprobe.setText(c.get("ffprobe", ""))
        self.sp_seg_min.setValue(float(c.get("min_segment", 8.0)))
        self.sp_seg.setValue(float(c.get("max_segment", 12.0)))
        self.sp_timeout.setValue(int(c.get("timeout", 900)))
        self.sp_scale.setValue(int(c.get("scale_long_edge", 0) or 0))
        self.sp_fps.setValue(int(c.get("force_loaded_fps", 0) or 0))
        self.chk_align.setChecked(bool(c.get("align_audio", True)))
        self.chk_inject.setChecked(bool(c.get("inject_save_audio", True)))
        self.chk_sync.setChecked(bool(c.get("sync_duration", False)))
        self.chk_resume.setChecked(bool(c.get("resume_existing", False)))
        self.chk_clean.setChecked(bool(c.get("clean_temp", False)))

    def _collect_config(self):
        self.cfg.update({
            "folder": self.le_folder.text().strip(),
            "comfy_url": self.le_comfy.text().strip(),
            "api_workflow": self.le_api.text().strip(),
            "output_dir": self.le_out.text().strip(),
            "ffmpeg": self.le_ffmpeg.text().strip() or "ffmpeg",
            "ffprobe": self.le_ffprobe.text().strip() or "ffprobe",
            "min_segment": self.sp_seg_min.value(),
            "max_segment": self.sp_seg.value(),
            "timeout": self.sp_timeout.value(),
            "scale_long_edge": self.sp_scale.value(),
            "force_loaded_fps": self.sp_fps.value(),
            "align_audio": self.chk_align.isChecked(),
            "inject_save_audio": self.chk_inject.isChecked(),
            "sync_duration": self.chk_sync.isChecked(),
            "resume_existing": self.chk_resume.isChecked(),
            "clean_temp": self.chk_clean.isChecked(),
        })
        save_config(self.cfg)
        return self.cfg

    def log(self, text):
        self.log_view.appendPlainText(text)

    def _pick_dir(self, lineedit):
        d = QFileDialog.getExistingDirectory(self, "选择文件夹", lineedit.text() or str(APP_DIR))
        if d:
            lineedit.setText(d)
            if lineedit is self.le_folder:
                self.scan_videos()

    def _pick_api(self):
        p, _ = QFileDialog.getOpenFileName(self, "选择 API 格式工作流 JSON", self.le_api.text(), "JSON (*.json)")
        if p:
            self.le_api.setText(p)

    def auto_select_api(self):
        """启动时自动扫描并选中带 api 字样的 JSON 工作流文件。"""
        path, candidates, reason = auto_detect_api_workflow(self.cfg)
        if path:
            self.le_api.setText(path)
            self.cfg["api_workflow"] = path
        if candidates:
            names = ", ".join(c.name for c in candidates)
            self.log(f"扫描到带 api 字样的 JSON（{len(candidates)} 个）: {names}")
        self.log("API 工作流: " + reason + ("  -> " + path if path else ""))

    def _check_all(self, checked):
        state = Qt.Checked if checked else Qt.Unchecked
        for i in range(self.list_videos.count()):
            self.list_videos.item(i).setCheckState(state)

    def scan_videos(self):
        folder = Path(self.le_folder.text().strip() or str(APP_DIR))
        if not folder.is_dir():
            return
        files = sorted(
            (p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTS),
            key=lambda p: p.name.lower(),
        )
        self.list_videos.clear()
        for p in files:
            item = QListWidgetItem(p.name + "   (读取时长中...)")
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked)
            item.setData(Qt.UserRole, str(p))
            self.list_videos.addItem(item)
        self.log(f"扫描到 {len(files)} 个视频: {folder}")
        if files:
            self.scan_worker = ScanWorker(files, self.le_ffprobe.text().strip() or "ffprobe")
            self.scan_worker.info.connect(
                lambda i, text: self.list_videos.item(i).setText(text)
                if i < self.list_videos.count() else None
            )
            self.scan_worker.start()

    def test_connection(self):
        cfg = self._collect_config()
        try:
            ComfyClient(cfg["comfy_url"]).check_server()
            self.log("ComfyUI 连接正常: " + cfg["comfy_url"])
            QMessageBox.information(self, "连接测试", "ComfyUI 连接正常。")
        except Exception as exc:
            self.log("ComfyUI 连接失败: " + str(exc))
            QMessageBox.warning(self, "连接测试", "连接失败:\n" + str(exc))

    def start_batch(self):
        if self.worker and self.worker.isRunning():
            return
        cfg = self._collect_config()
        videos = [
            Path(self.list_videos.item(i).data(Qt.UserRole))
            for i in range(self.list_videos.count())
            if self.list_videos.item(i).checkState() == Qt.Checked
        ]
        if not videos:
            QMessageBox.warning(self, "提示", "请先勾选至少一个视频。")
            return
        if cfg["min_segment"] >= cfg["max_segment"]:
            QMessageBox.warning(self, "提示", "单段时长的最小值必须小于最大值。")
            return
        api = Path(cfg["api_workflow"])
        if not api.is_file():
            # 配置里的路径失效时，现场再自动扫描一次（尽量免除手动选择）
            api_str, _cands, _reason = auto_detect_api_workflow(cfg)
            if api_str:
                api = Path(api_str)
                self.le_api.setText(api_str)
                cfg["api_workflow"] = api_str
                self.log("自动补充 API 工作流: " + api_str)
        if not api.is_file():
            QMessageBox.warning(
                self, "提示",
                "API 工作流 JSON 不存在，且未扫描到带 api 字样的 JSON 文件。\n" + str(api),
            )
            return
        try:
            with open(api, "r", encoding="utf-8") as f:
                validate_api_workflow(json.load(f))
        except Exception as exc:
            QMessageBox.warning(self, "提示", "API 工作流无效:\n" + str(exc))
            return

        self.worker = BatchWorker(videos, cfg)
        self.worker.log_sig.connect(self.log)
        self.worker.progress_sig.connect(
            lambda v, m: (self.bar.setRange(0, max(m, 1)), self.bar.setValue(v))
        )
        self.worker.status_sig.connect(self.lb_status.setText)
        self.worker.done_sig.connect(self._on_done)
        self.btn_start.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.bar.setValue(0)
        self.log(
            f"开始批处理，共 {len(videos)} 个视频，按关键帧切分 "
            f"{cfg['min_segment']:g}~{cfg['max_segment']:g} 秒（无损拷贝）"
        )
        self.worker.start()

    def stop_batch(self):
        if self.worker and self.worker.isRunning():
            self.worker.stop()
            self.btn_stop.setEnabled(False)
            self.lb_status.setText("正在停止（等待当前片段结束）...")

    def _on_done(self, ok, message):
        self.btn_start.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self.lb_status.setText("完成" if ok else "已结束")
        self.log(message)
        if ok:
            QMessageBox.information(self, "批处理完成", message)
        else:
            QMessageBox.warning(self, "批处理未全部完成", message[:800])

    def closeEvent(self, event):
        if self.worker and self.worker.isRunning():
            self.worker.stop()
            self.worker.wait(3000)
        save_config(self.cfg)
        event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    win = MainWindow()
    win.show()
    sys.exit(app.exec_())
