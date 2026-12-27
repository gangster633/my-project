"""FFmpeg 영상 엔진: 음성 다듬기, 화면 효과(켄번즈), 장면 전환, 자막(ASS), 배경음 덕킹, 로고, 썸네일.

필터에 윈도우 경로(C:\\...)를 넣으면 이스케이프가 까다로우므로, 항상 프로젝트 폴더를 작업 폴더(cwd)로 두고
상대 경로만 쓴다.
"""
import json
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
# 창 없이 + 우선순위 '낮음'으로 실행: 영상 만드는 동안에도 다른 프로그램이 먹통이 되지 않게
# 1.3.46: 우선순위 '낮음'은 다른 프로그램이 조금만 바빠도 영상 작업이 한참 밀려 되돌렸다(먹통 원인은 메모리였고 그건 고침)
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CLIP_THREADS = 2  # 장면·전환 클립 하나가 쓸 스레드 수. pipeline 이 코어 수 ÷ 동시 작업 수로 정한다


class RenderError(Exception):
    pass


# ---------------- 실행 파일 ----------------

def tool(name):
    """프로그램 폴더의 tools/ffmpeg.exe 를 먼저, 없으면 PATH 에서 찾는다."""
    exe = name + (".exe" if sys.platform == "win32" else "")
    for d in (HERE.parent / "tools", HERE / "tools"):
        if (d / exe).exists():
            return str(d / exe)
    found = shutil.which(name)
    if not found:
        raise RenderError(f"{name} 을 찾지 못했습니다. 프로그램 폴더의 tools 안에 {exe} 가 있어야 합니다.")
    return found


_major = []


def ffmpeg_major():
    """ffmpeg 주 버전. 7 부터 -filter_complex_script 대신 -/filter_complex 를 쓴다 (8 이상에서는 옛 옵션이 없다)."""
    if not _major:
        try:
            out = subprocess.run([tool("ffmpeg"), "-hide_banner", "-version"], capture_output=True, text=True,
                                 creationflags=NOWIN).stdout
            m = re.match(r"ffmpeg version n?(\d+)\.", out)
            _major.append(int(m.group(1)) if m else 99)  # 개발판(N-xxxx)은 최신으로 본다
        except (OSError, RenderError):
            _major.append(99)
    return _major[0]


# ---------------- 영상 인코더 (그래픽카드 가속) ----------------

# 그래픽카드 인코더는 CPU(x264)보다 5~10배 빠르다. 실제로 1프레임을 만들어 보고 되는 것만 쓴다.
HW_ENCODERS = {
    "nvenc": ("NVIDIA 그래픽카드", ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "21", "-b:v", "0", "-pix_fmt", "yuv420p"]),
    "qsv": ("인텔 그래픽", ["-c:v", "h264_qsv", "-preset", "faster", "-global_quality", "22", "-pix_fmt", "nv12"]),
    "amf": ("AMD 그래픽카드", ["-c:v", "h264_amf", "-quality", "speed", "-rc", "cqp", "-qp_i", "20", "-qp_p", "22", "-pix_fmt", "yuv420p"]),
}
CPU_ENCODER = ("CPU", ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"])
_hw = {}


def _hw_works(key):
    if key not in _hw:
        try:
            run(["-f", "lavfi", "-i", "color=c=gray:s=1280x720:r=30:d=0.2"] + HW_ENCODERS[key][1] + ["-f", "null", "-"], timeout=30)
            _hw[key] = True
        except (RenderError, OSError, subprocess.SubprocessError):
            _hw[key] = False
    return _hw[key]


def pick_encoder(pref="auto"):
    """(이름, ffmpeg 인자, 키). pref: auto(되는 그래픽카드 → CPU), cpu, nvenc, qsv, amf."""
    if pref in HW_ENCODERS and _hw_works(pref):
        return HW_ENCODERS[pref][0], HW_ENCODERS[pref][1], pref
    if pref == "auto":
        for k in HW_ENCODERS:
            if _hw_works(k):
                return HW_ENCODERS[k][0], HW_ENCODERS[k][1], k
    return CPU_ENCODER[0], CPU_ENCODER[1], "cpu"


def ffmpeg_ok():
    try:
        tool("ffmpeg")
        tool("ffprobe")
        return True
    except RenderError:
        return False


# 지금 돌고 있는 FFmpeg 프로세스. 프로그램을 끌 때(새 버전 실행 등) 함께 끄지 않으면 남아서 파일을 붙잡는다(WinError 32).
ACTIVE = set()


def kill_all():
    for p in list(ACTIVE):
        try:
            p.kill()
        except Exception:
            pass


def run(args, cwd=None, timeout=None, progress=None, total=None):
    """ffmpeg 실행. progress(초) 콜백이 있으면 진행 시간을 알려 준다."""
    cmd = [tool("ffmpeg"), "-hide_banner", "-y", "-loglevel", "error"]
    if progress:
        cmd += ["-progress", "pipe:1", "-nostats"]
    cmd += [str(a) for a in args]
    if not progress:
        p = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             encoding="utf-8", errors="replace", creationflags=NOWIN)
        ACTIVE.add(p)
        try:
            _, stderr = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            raise
        finally:
            ACTIVE.discard(p)
        if p.returncode != 0:
            raise RenderError("ffmpeg 오류: " + (stderr or "").strip()[-1200:])
        return
    p = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         encoding="utf-8", errors="replace", creationflags=NOWIN)
    ACTIVE.add(p)
    err = []
    import threading
    t = threading.Thread(target=lambda: err.extend(p.stderr), daemon=True)
    t.start()
    for line in p.stdout:
        if line.startswith("out_time_us="):
            try:
                progress(int(line.split("=")[1]) / 1e6)
            except ValueError:
                pass
    p.wait()
    ACTIVE.discard(p)
    t.join(2)
    if p.returncode != 0:
        raise RenderError("ffmpeg 오류: " + "".join(err).strip()[-1200:])


def duration(path):
    p = subprocess.run([tool("ffprobe"), "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
                       capture_output=True, text=True, creationflags=NOWIN)
    try:
        return float(json.loads(p.stdout)["format"]["duration"])
    except (ValueError, KeyError):
        raise RenderError(f"길이를 읽지 못했습니다: {path}")


def media_info(path):
    p = subprocess.run([tool("ffprobe"), "-v", "error", "-show_entries", "stream=codec_type,width,height:format=duration",
                        "-of", "json", str(path)], capture_output=True, text=True, creationflags=NOWIN)
    try:
        return json.loads(p.stdout)
    except ValueError:
        return {}


# ---------------- 음성 ----------------

def clean_voice(src, dst, speed=1.0, trim=True, compress=None):
    """문장 음성을 44.1kHz 모노 wav 로. 앞뒤 무음 자르기, 긴 무음 줄이기, 속도 조절(atempo)."""
    f = []
    if trim:
        f.append("silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.03")
        f += ["areverse", "silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.05", "areverse"]
    if compress:
        f.append(f"silenceremove=stop_periods=-1:stop_duration={compress['min']}:stop_threshold={compress['db']}dB:stop_silence={compress['keep']}")
    if abs(speed - 1.0) > 0.01:
        s = max(0.5, min(2.0, speed))
        f.append(f"atempo={s:.3f}")
    args = ["-i", src]
    if f:
        args += ["-af", ",".join(f)]
    args += ["-ar", "44100", "-ac", "1", "-c:a", "pcm_s16le", dst]
    run(args)


def silent_wav(dst, seconds):
    run(["-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", f"{max(0.2, seconds):.3f}", "-c:a", "pcm_s16le", dst])


def concat_audio(parts, gaps, dst, workdir):
    """parts: wav 목록, gaps: 각 문장 뒤 쉼(초). 문장 시작·끝 시각 목록을 돌려준다."""
    workdir = Path(workdir)
    lst, t, times = [], 0.0, []
    sil_cache = {}
    for i, (p, g) in enumerate(zip(parts, gaps)):
        d = duration(p)
        times.append((round(t, 3), round(t + d, 3)))
        lst.append(Path(p).resolve().as_posix())
        t += d
        if g > 0:
            key = round(g, 2)
            if key not in sil_cache:
                sp = workdir / f"gap_{int(key * 1000)}.wav"
                silent_wav(sp, key)
                sil_cache[key] = sp.resolve().as_posix()
            lst.append(sil_cache[key])
            t += key
    listfile = workdir / "concat.txt"
    q = lambda x: x.replace("'", "'\\''")  # noqa: E731 - concat 목록의 작은따옴표 이스케이프
    listfile.write_text("".join(f"file '{q(x)}'\n" for x in lst), encoding="utf-8")
    run(["-f", "concat", "-safe", "0", "-i", listfile, "-c:a", "pcm_s16le", "-ar", "44100", "-ac", "1", dst])
    return times, round(t, 3)


# ---------------- 글꼴 ----------------

def font_family(path):
    """TTF/OTF/TTC 이름표에서 글꼴 이름(한국어 우선)을 읽는다."""
    try:
        data = Path(path).read_bytes()
        off = 0
        if data[:4] == b"ttcf":
            off = struct.unpack(">I", data[12:16])[0]
        num = struct.unpack(">H", data[off + 4:off + 6])[0]
        for i in range(num):
            rec = off + 12 + i * 16
            tag = data[rec:rec + 4]
            if tag == b"name":
                toff = struct.unpack(">I", data[rec + 8:rec + 12])[0]
                count, soff = struct.unpack(">HH", data[toff + 2:toff + 6])
                names = {}
                for j in range(count):
                    r = toff + 6 + j * 12
                    pid, eid, lid, nid, ln, so = struct.unpack(">HHHHHH", data[r:r + 12])
                    if nid not in (1, 16):
                        continue
                    raw = data[toff + soff + so: toff + soff + so + ln]
                    try:
                        s = raw.decode("utf-16-be") if pid in (0, 3) else raw.decode("latin-1")
                    except UnicodeDecodeError:
                        continue
                    names[(nid, lid)] = s
                for k in ((16, 0x0409), (1, 0x0409), (1, 0x0412), (16, 0x0412)):
                    if k in names:
                        return names[k]
                if names:
                    return next(iter(names.values()))
    except (OSError, struct.error, IndexError):
        pass
    return Path(path).stem


def system_fonts(user_dir=None):
    """자막에 쓸 수 있는 글꼴 [{file, family}]. 한국어 글꼴을 앞에."""
    dirs = []
    if user_dir:
        dirs.append(Path(user_dir))
    if sys.platform == "win32":
        dirs += [Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts",
                 Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/Windows/Fonts"]
    else:
        dirs += [Path("/usr/share/fonts"), Path.home() / ".fonts"]
    ko_hint = re.compile(r"malgun|gulim|batang|dotum|gungsuh|nanum|noto.*(cjk|kr)|gmarket|pretendard|jalnan|black ?han|do ?hyeon|jua|spoqa|ibm ?plex ?sans ?kr|wqy|apple ?sd|cafe24|tmon|yeon|maru|s-core|one ?mobile|binggrae", re.I)
    out, seen = [], set()
    for d in dirs:
        if not d.exists():
            continue
        for f in sorted(d.rglob("*")):
            if f.suffix.lower() not in (".ttf", ".otf", ".ttc") or f.name.lower() in seen:
                continue
            if user_dir and d == Path(user_dir) or ko_hint.search(f.name):
                seen.add(f.name.lower())
                out.append({"file": str(f), "family": font_family(f), "user": bool(user_dir and d == Path(user_dir))})
    return out


def default_font():
    fonts = system_fonts()
    for pref in ("malgunbd", "malgun", "NanumGothicBold", "NotoSansCJK-Bold", "wqy-zenhei"):
        for f in fonts:
            if Path(f["file"]).stem.lower().startswith(pref.lower()):
                return f
    return fonts[0] if fonts else None


# ---------------- 그림 ----------------

def _dt_text(workdir, name, text):
    p = Path(workdir) / name
    # 글자는 drawtext 의 expansion=none 과 함께 쓴다. 기본값이면 "30%" 의 % 를 특수 기호(%{...})로 읽어
    # 줄이 사라지거나(FFmpeg 6) "Stray %" 오류가 난다(FFmpeg 7 이상).
    p.write_text(text, encoding="utf-8")
    return name


def placeholder_image(workdir, out_name, text, idx, w, h, font_rel):
    """키 없이 흐름을 확인하는 자리표시 그림 (장면 설명 글자를 넣은 그라데이션 카드)."""
    palettes = [("0x1e3a5f", "0x0f766e"), ("0x3b1f5c", "0x9d174d"), ("0x14532d", "0x0e7490"),
                ("0x7c2d12", "0x854d0e"), ("0x1e1b4b", "0x1d4ed8"), ("0x3f3f46", "0x0f766e")]
    a, b = palettes[idx % len(palettes)]
    wrapped = "\n".join(_wrap(text, 22 if w >= h else 12))[:200]
    tf = _dt_text(workdir, f"_ph_{idx}.txt", wrapped)
    num = _dt_text(workdir, f"_phn_{idx}.txt", f"장면 {idx + 1}")
    fs = int(h * 0.055)
    vf = (f"drawtext=expansion=none:fontfile={font_rel}:textfile={tf}:fontcolor=white:fontsize={fs}:line_spacing={fs // 3}:"
          f"x=(w-text_w)/2:y=(h-text_h)/2:box=0,"
          f"drawtext=expansion=none:fontfile={font_rel}:textfile={num}:fontcolor=white@0.6:fontsize={fs // 2}:x={fs // 2}:y={fs // 2}")
    run(["-f", "lavfi", "-i", f"gradients=s={w}x{h}:c0={a}:c1={b}:x0=0:y0=0:x1={w}:y1={h}:d=1",
         "-frames:v", "1", "-vf", vf, out_name], cwd=workdir)


def _wrap(text, n):
    lines, cur = [], ""
    for word in text.split():
        if cur and len(cur) + len(word) + 1 > n:
            lines.append(cur)
            cur = word
        else:
            cur = (cur + " " + word).strip()
    if cur:
        lines.append(cur)
    return lines[:6]


# ---------------- 장면 클립 ----------------

MOTIONS = ["zoom_in", "zoom_out", "pan_left", "pan_right", "pan_up", "pan_down"]


# 화면 효과 방식이 바뀌면 올린다 (예전에 만든 장면 클립을 다시 만들게 하는 표시)
MOTION_VERSION = 3  # 3: 전환 구간 경계에 키프레임(이어 붙이기 방식 변경)


def _perspective(motion, frames, strength=0.12):
    """켄번즈(줌·이동)를 perspective 필터로. zoompan 은 위치를 정수 픽셀로 반올림해 느린 움직임에서
    프레임마다 툭툭 흔들린다. perspective 는 픽셀 사이 위치까지 보간해서 매끄럽다(측정: 흔들림 약 1/8)."""
    N = max(frames - 1, 1)
    e = f"(0.5-0.5*cos(PI*min(in/{N},1)))"  # 부드럽게 시작·끝
    z1 = 1 + strength
    if motion == "zoom_in":
        z, fx, fy = f"(1+{strength}*{e})", "0.5", "0.5"
    elif motion == "zoom_out":
        z, fx, fy = f"({z1}-{strength}*{e})", "0.5", "0.5"
    elif motion == "pan_left":
        z, fx, fy = f"{z1}", f"(1-{e})", "0.5"
    elif motion == "pan_right":
        z, fx, fy = f"{z1}", e, "0.5"
    elif motion == "pan_up":
        z, fx, fy = f"{z1}", "0.5", f"(1-{e})"
    elif motion == "pan_down":
        z, fx, fy = f"{z1}", "0.5", e
    else:
        return None
    # 보여 줄 영역: 크기 W/z × H/z, 왼쪽 위 = (W - W/z)*fx, (H - H/z)*fy
    l, t = f"(W-W/{z})*{fx}", f"(H-H/{z})*{fy}"
    r, b = f"({l}+W/{z})", f"({t}+H/{z})"
    return (f"perspective=x0='{l}':y0='{t}':x1='{r}':y1='{t}':x2='{l}':y2='{b}':x3='{r}':y3='{b}'"
            f":interpolation=linear:sense=source:eval=frame")


def prepare_still(src, dst, w, h, vertical_blur, factor=1):
    """그림을 화면비에 맞춰 (factor 배) 크기로 준비. 세로 영상에 가로 그림이면 흐린 배경 + 가운데 배치."""
    W, H = w * factor, h * factor
    info = media_info(src)
    sw = sh = 0
    for s in info.get("streams", []):
        if s.get("codec_type") == "video":
            sw, sh = s.get("width", 0), s.get("height", 0)
    if vertical_blur and sw and sh and (sw / sh) > (w / h) * 1.25:
        fc = (f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=40:2,eq=brightness=-0.15[bg];"
              f"[0:v]scale={W}:-2[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2")
        run(["-i", src, "-filter_complex", fc, "-frames:v", "1", dst])
    else:
        run(["-i", src, "-vf", f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1", "-frames:v", "1", dst])


def _clip_enc(fps, keyframes=None):
    """장면·전환 클립 공통 인코딩. B프레임을 끄고 몸통 시작 프레임을 키프레임으로 두어,
    최종 단계에서 다시 계산 없이 프레임 단위로 정확히 잘라 이어 붙일 수 있게 한다."""
    enc = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", "-r", str(fps), "-an",
           "-threads", str(CLIP_THREADS), "-bf", "0"]
    ks = sorted({int(k) for k in (keyframes or []) if int(k) > 0})
    if ks:
        enc += ["-force_key_frames", "expr:" + "+".join(f"eq(n,{k})" for k in ks)]
    return enc


def scene_clip(src, dst, dur, motion, w, h, fps=30, is_video=False, fill="freeze", vertical_blur=False, workdir=None, strength=0.12,
               keyframes=None):
    """장면 하나를 dur 초짜리 무음 mp4 로. keyframes: 키프레임으로 둘 프레임 번호들."""
    # 장면 클립은 여러 개를 동시에 만드므로 하나당 인코딩 스레드를 2개로 묶는다(코어 수보다 훨씬 많은 스레드가 몰려 컴퓨터가 멈추지 않게)
    enc = _clip_enc(fps, keyframes)
    if is_video:
        src_d = duration(src)
        args = []
        if fill == "loop" and src_d < dur:
            args += ["-stream_loop", "-1"]
        args += ["-i", src]
        vf = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1,fps={fps}"
        if fill != "loop" and src_d < dur:
            vf += f",tpad=stop_mode=clone:stop_duration={dur - src_d + 0.5:.3f}"
        run(["-filter_threads", str(CLIP_THREADS)] + args + ["-t", f"{dur:.3f}", "-vf", vf] + enc + [dst])
        return
    frames = max(int(round(dur * fps)), 1)
    prep = Path(workdir or Path(dst).parent) / (Path(dst).stem + "_prep.png")
    prepare_still(src, prep, w, h, vertical_blur)
    eff = _perspective(motion, frames, strength)
    # 그림은 한 번만 읽어 loop 로 복제한다(-loop 1 은 프레임마다 PNG 를 다시 읽어 느리다).
    # 움직임 계산 전에 yuv420p 로 바꾸면 처리할 화소가 절반이라 더 빠르다. 결과 화면은 같다.
    vf = (f"format=yuv420p,loop=loop={frames - 1}:size=1:start=0,setpts=N/{fps}/TB,"
          + (eff + "," if eff else "") + "setsar=1")
    run(["-filter_threads", str(CLIP_THREADS), "-i", prep, "-vf", vf, "-frames:v", str(frames)] + enc + [dst])
    try:
        prep.unlink()
    except OSError:
        pass


def transition_clip(a, a_start, b, frames, name, dst, fps=30, cwd=None):
    """앞 클립 a 의 a_start 번째 프레임부터, 뒤 클립 b 의 처음부터 frames 장을 전환 효과로 섞은 짧은 클립."""
    d = frames / fps
    name = "fade" if name in (None, "", "cut") else name
    fc = (f"[0:v]trim=start_frame={a_start}:end_frame={a_start + frames},setpts=PTS-STARTPTS[a];"
          f"[1:v]trim=end_frame={frames},setpts=PTS-STARTPTS[b];"
          f"[a][b]xfade=transition={name}:duration={d:.4f}:offset=0,format=yuv420p[v]")
    run(["-threads", "1", "-i", a, "-threads", "1", "-i", b, "-filter_complex", fc, "-map", "[v]",
         "-frames:v", str(frames)] + _clip_enc(fps) + [dst], cwd=cwd)


def write_join_list(path, parts, fps=30):
    """parts: [(파일, 시작 프레임, 끝 프레임 또는 None)]. FFmpeg concat 목록으로 쓴다(한 번에 한 파일만 열어 가볍다)."""
    lines = ["ffconcat version 1.0"]
    for f, a, b in parts:
        lines.append(f"file '{f}'")
        # 소수점 반올림으로 한 프레임이 더 들어오거나 빠지지 않게, 시작은 프레임 시각보다 살짝 뒤(같은 키프레임에서 시작),
        # 끝은 반 프레임 앞에서 자른다
        if a:
            lines.append(f"inpoint {(a + 0.25) / fps:.6f}")
        if b is not None:
            lines.append(f"outpoint {(b - 0.5) / fps:.6f}")
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------- 자막 ----------------

def _ass_color(hex_color, alpha=0):
    h = (hex_color or "#ffffff").lstrip("#")
    if len(h) != 6:
        h = "ffffff"
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H{alpha:02X}{b}{g}{r}".upper()


def _ts(t):
    t = max(0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def _text_units(line):
    """한 줄의 대략적인 너비(글자 크기 배수). 한글·기호는 1, 영문·숫자는 0.6, 띄어쓰기는 0.3."""
    u = 0.0
    for ch in line:
        u += 0.3 if ch == " " else (0.6 if ord(ch) < 128 else 1.0)
    return max(u, 1.0)


def _cta_size(cta, w, st):
    """쇼츠 끝 안내 문구 글자 크기(px). 원하는 크기(화면 폭 비율)로 하되, 가장 긴 줄이 화면 폭(띠 여백 포함)을 넘지 않게 줄인다."""
    want = float(st.get("cta_size", 0.13))
    if not cta:
        return int(w * want)
    return int(w * min(want, _cta_fit(cta)))


def _cta_fit(cta):
    longest = max(_text_units(l) for l in str(cta[0]).split("\n"))
    return 0.86 / longest  # 화면 폭의 86% 안에 들어가게 (띠 여백 몫을 뺀 값)


def _cta_scale_y(cta, st):
    """폭이 꽉 차서 더 키울 수 없으면 글자를 세로로 늘려 더 크게 보이게 한다(최대 1.4배)."""
    if not cta:
        return 100
    want, fit = float(st.get("cta_size", 0.13)), _cta_fit(cta)
    return int(min(max(want / fit, 1.0), 1.4) * 100)


BADGE_Y = 0.765  # 버튼형 안내의 세로 위치(화면 높이 비율). 유튜브가 띄우는 채널·제목 줄 바로 위


def _pill(pw, ph):
    """둥근 알약 모양(ASS 그리기 명령). 왼쪽 위가 (0,0)."""
    r, c = ph / 2, ph / 2 * 0.5523
    n = lambda v: f"{v:.0f}"
    return (f"m {n(r)} 0 l {n(pw - r)} 0 b {n(pw - r + c)} 0 {n(pw)} {n(r - c)} {n(pw)} {n(r)} "
            f"b {n(pw)} {n(r + c)} {n(pw - r + c)} {n(ph)} {n(pw - r)} {n(ph)} l {n(r)} {n(ph)} "
            f"b {n(r - c)} {n(ph)} 0 {n(r + c)} 0 {n(r)} b 0 {n(r - c)} {n(r - c)} 0 {n(r)} 0")


def _chevron(sz):
    """아래를 가리키는 꺾쇠(∨) 한 개. 폭 sz."""
    t = sz * 0.26
    n = lambda v: f"{v:.0f}"
    return f"m 0 0 l {n(t)} 0 l {n(sz / 2)} {n(sz / 2 - t * 0.4)} l {n(sz - t)} 0 l {n(sz)} 0 l {n(sz / 2)} {n(sz / 2 + t * 0.6)}"


def _badge_lines(cta, st, w, h, font):
    """쇼츠 아래쪽 분홍 버튼형 안내('전체 영상은 아래 버튼에서')와 깜빡이며 내려가는 꺾쇠 두 개."""
    text = " ".join(l.strip() for l in str(cta[0]).replace("\r", "").split("\n") if l.strip())
    text = text.replace("\\", "").replace("{", "(").replace("}", ")")
    t0, t1 = cta[1], cta[2]
    color = st.get("cta_color") or "#f07b85"
    units = _text_units(text)
    fs = int(min(w * float(st.get("cta_size", 0.13)) * 0.42, w * 0.80 / units))
    pw, ph = units * fs + fs * 1.3, fs * 1.75
    cx, cy = w // 2, int(h * BADGE_Y)
    fill = _ass_color(color)
    out = [f"Dialogue: 3,{_ts(t0)},{_ts(t1)},Badge,,0,0,0,,{{\\an7\\pos({cx - pw / 2:.0f},{cy - ph / 2:.0f})\\bord0\\shad{max(w * 0.004, 2):.0f}\\4a&H90&\\1c{fill}\\fad(300,0)\\p1}}{_pill(pw, ph)}{{\\p0}}",
           f"Dialogue: 4,{_ts(t0)},{_ts(t1)},Badge,,0,0,0,,{{\\an5\\pos({cx},{cy})\\fn{font}\\fs{fs}\\b1\\1c&HFFFFFF&\\bord0\\shad0\\fad(300,0)}}{text}"]
    # 꺾쇠: 0.9초마다 살짝 내려가며 나타났다 사라짐 (아래를 보라는 신호)
    cz = int(fs * 1.25)
    x = cx - cz // 2
    y = cy + ph / 2 + fs * 0.35
    k = t0
    while k < t1 - 0.2:
        e = min(k + 0.9, t1)
        for j in range(2):
            yy = y + j * cz * 0.5
            out.append(f"Dialogue: 3,{_ts(k)},{_ts(e)},Badge,,0,0,0,,{{\\an7\\move({x},{yy:.0f},{x},{yy + fs * 0.3:.0f})\\bord{max(w * 0.003, 2):.0f}\\3c&H000000&\\3a&HC0&\\shad0\\1c{fill}"
                       f"\\alpha&HFF&\\t(0,250,\\alpha&H00&)\\t(600,900,\\alpha&HFF&)\\p1}}{_chevron(cz)}{{\\p0}}")
        k = e
    return out


def _text_width(line, fs):
    """글자 폭 어림값(픽셀): 한글 1em, 공백 0.3em, 영문·숫자·문장부호 0.55em."""
    wd = 0.0
    for ch in line:
        wd += 0.3 if ch == " " else (0.55 if ord(ch) < 0x1100 else 0.98)
    return wd * fs


def _title_margin(st, w, h):
    """쇼츠 제목 글자의 위쪽 여백. 크림색 띠가 있으면 띠를 화면 맨 위에 붙인다."""
    if st.get("title_banner"):
        return int(int(w * float(st.get("title_size", 0.075))) * 0.45)
    return int(h * 0.09)


def _pill_line(s, e, text, fs, st, w, h, margin_v):
    """자막 뒤에 긴 타원형(알약 모양) 틀을 그리는 ASS 줄. 글자 아래쪽이 h - margin_v 에 온다."""
    rows = [r for r in text.split("\n") if r.strip()] or [text]
    tw = max(_text_width(r, fs) for r in rows)
    padx, pady = fs * 0.75, fs * 0.28
    bw = min(tw + 2 * padx, w * 0.96)
    bh = len(rows) * fs * 1.18 + 2 * pady
    x0 = (w - bw) / 2
    y0 = h - margin_v + pady * 0.9 - bh
    r = min(bh / 2, bw / 2)
    c = 0.552 * r
    path = (f"m {r:.0f} 0 l {bw - r:.0f} 0 b {bw - r + c:.0f} 0 {bw:.0f} {r - c:.0f} {bw:.0f} {r:.0f} "
            f"b {bw:.0f} {r + c:.0f} {bw - r + c:.0f} {bh:.0f} {bw - r:.0f} {bh:.0f} l {r:.0f} {bh:.0f} "
            f"b {r - c:.0f} {bh:.0f} 0 {r + c:.0f} 0 {r:.0f} b 0 {r - c:.0f} {r - c:.0f} 0 {r:.0f} 0")
    alpha = int(255 * (1 - float(st.get("box_opacity", 0.6))))
    fill = _ass_color(st.get("box_color", "#000000"))
    edge = _ass_color(st.get("box_edge", "#5a3a22"))
    tags = (f"{{\\an7\\pos({x0:.0f},{y0:.0f})\\bord{max(2, w * 0.003):.1f}\\shad0\\1c{fill}&\\3c{edge}&"
            f"\\1a&H{alpha:02X}&\\p1}}")
    return f"Dialogue: 0,{_ts(s)},{_ts(e)},Badge,,0,0,0,,{tags}{path}{{\\p0}}"


def write_ass(path, cues, st, w, h, title=None, title_end=None, cta=None):
    """cues: [(start, end, text)]. st: 자막 스타일 설정. title: 쇼츠 위쪽에 고정할 제목.
    cta: (문구, 시작, 끝) 쇼츠 끝에 화면 가운데 아래쪽에 띄우는 안내 문구."""
    scale = h / 1080 if w >= h else w / 1080
    size = int(st.get("size", 17) * 3.2 * scale)  # 화면 높이 1080 기준 17 -> 약 54px
    pos = st.get("position", "bottom")
    align = {"bottom": 2, "center": 5, "top": 8}.get(pos, 2)
    margin_v = int(h * float(st.get("margin", 0.08))) if pos != "center" else 0
    box = st.get("box", True)
    back_alpha = int(255 * (1 - float(st.get("box_opacity", 0.6))))
    font = st.get("font_family") or "Malgun Gothic"
    fmt = (f"{size},{{primary}},&H000000FF,{{outline_c}},{{back_c}},{-1 if st.get('bold', True) else 0},0,0,0,100,100,0,"
           f"{float(st.get('angle', 0)):.1f},{{border}},{{outline}},0,{align},{int(w * 0.06)},{int(w * 0.06)},{margin_v},1")
    text_style = fmt.format(primary=_ass_color(st.get("color", "#ffffff")),
                            outline_c=_ass_color(st.get("outline_color", "#000000")),
                            back_c="&H80000000", border=1,
                            outline=f"{(0 if box else float(st.get('outline', 1.5)) * scale * 2):.1f}")
    # 띠(박스)는 따로 한 번만 그린다. 글자색을 바꿔도 박스에 이음매가 생기지 않게.
    box_style = fmt.format(primary="&HFF000000", outline_c=_ass_color(st.get("box_color", "#000000"), back_alpha),
                           back_c=_ass_color(st.get("box_color", "#000000"), back_alpha), border=3,
                           outline=f"{float(st.get('box_pad', 1.5)) * scale * 6:.1f}")
    lines = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {w}", f"PlayResY: {h}", f"WrapStyle: {int(st.get('wrap_style', 2))}", "ScaledBorderAndShadow: yes", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Text,{font},{text_style}",
        f"Style: Box,{font},{box_style}",
        f"Style: Title,{st.get('title_font') or font},{int(w * float(st.get('title_size', 0.075)))},{_ass_color(st.get('title_color', '#ffffff'))},&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,{w * 0.01:.1f},{w * 0.004:.1f},8,{int(w * 0.06)},{int(w * 0.06)},{_title_margin(st, w, h)},1",
        f"Style: Badge,{font},{int(w * 0.05)},&H00FFFFFF,&H000000FF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1",
        f"Style: Cta,{font},{_cta_size(cta, w, st)},&H0000E6FF,&H000000FF,&H40000000,&H40000000,-1,0,0,0,100,{_cta_scale_y(cta, st)},0,0,3,{w * 0.03:.1f},0,5,0,0,0,1",
        "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    accent = _ass_color(st.get("accent", "#ffd400"))
    base = _ass_color(st.get("color", "#ffffff"))
    if title:
        t = title.replace("{", "(").replace("}", ")").replace("\n", "\\N")
        banner = st.get("title_banner")
        if banner:
            # 크림색 띠: 화면 폭 전체를 덮는 사각형을 제목 뒤에 그린다 (위아래 가는 테두리 포함)
            fs = int(w * float(st.get("title_size", 0.075)))
            n = title.count("\n") + 1
            pad = int(fs * 0.45)
            top = _title_margin(st, w, h) - pad
            bh = int(n * fs * 1.0) + 2 * pad
            edge = max(2, int(h * 0.003))
            end = _ts(title_end or 3600)
            shape = "{\\an7\\pos(0,%d)\\bord0\\shad0\\1c%s&\\p1}m 0 0 l %d 0 %d %d 0 %d{\\p0}"
            lines.append(f"Dialogue: 1,{_ts(0)},{end},Badge,,0,0,0,," + shape % (top, _ass_color(banner), w, w, bh, bh))
            ec = _ass_color(st.get("title_banner_edge", "#5a3a22"))
            for y in (top, top + bh - edge):
                lines.append(f"Dialogue: 1,{_ts(0)},{end},Badge,,0,0,0,," + shape % (y, ec, w, w, edge, edge))
            t = "{\\bord0\\shad0}" + t
        lines.append(f"Dialogue: 2,{_ts(0)},{_ts(title_end or 3600)},Title,,0,0,0,,{t}")
    if cta and st.get("cta_style") == "badge":
        lines += _badge_lines(cta, st, w, h, font)
    elif cta:
        t = cta[0].replace("\\", "").replace("{", "(").replace("}", ")").replace("\r", "").replace("\n", "\\N")
        lines.append(f"Dialogue: 3,{_ts(cta[1])},{_ts(cta[2])},Cta,,0,0,0,,{{\\pos({w // 2},{int(h * 0.5)})\\fad(350,0)}}{t}")
    for s, e, text in cues:
        t = text.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", "\\N")
        if box and st.get("box_shape") == "pill" and pos == "bottom":
            lines.append(_pill_line(s, e, text, size, st, w, h, margin_v))
        elif box:
            lines.append(f"Dialogue: 0,{_ts(s)},{_ts(e)},Box,,0,0,0,,{t}")
        if st.get("highlight_numbers", True):
            t = re.sub(r"(\d[\d,.]*\s?(?:%|퍼센트|[만억조천]?\s?원|주|년|배|명|개|위)?)", lambda m: "{\\c" + accent + "}" + m.group(1) + "{\\c" + base + "}", t)
        lines.append(f"Dialogue: 1,{_ts(s)},{_ts(e)},Text,,0,0,0,,{t}")
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8-sig")


def speed_up(src, dst, speed, fps=30, encoder=None, cwd=None):
    """완성된 영상을 speed 배로 빠르게 (목소리 높이는 그대로). 쇼츠용."""
    speed = float(speed)
    fc = f"[0:v]setpts=PTS/{speed:.4f}[v];[0:a]atempo={speed:.4f}[a]"
    head = ["-i", src, "-filter_complex", fc, "-map", "[v]", "-map", "[a]"]
    tail = ["-r", str(fps), "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", dst]
    venc = list(encoder or CPU_ENCODER[1])
    try:
        run(head + venc + tail, cwd=cwd)
    except RenderError:
        if venc == CPU_ENCODER[1]:
            raise
        run(head + CPU_ENCODER[1] + tail, cwd=cwd)


def write_srt(path, cues):
    def ts(t):
        ms = int(round(max(0, t) * 1000))
        h, ms = divmod(ms, 3600000)
        m, ms = divmod(ms, 60000)
        s, ms = divmod(ms, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"
    Path(path).write_text("".join(f"{i}\n{ts(s)} --> {ts(e)}\n{t}\n\n" for i, (s, e, t) in enumerate(cues, 1)), encoding="utf-8-sig")


# ---------------- 최종 합성 ----------------

def final_render(workdir, clips, scene_times, transitions, narration, out, w, h, fps=30, trans_dur=0.5,
                 ass=None, fontsdir=None, logo=None, logo_cfg=None, bgm=None, bgm_cfg=None, total=None, progress=None,
                 encoder=None, joined=None):
    """clips: 장면 클립 상대경로(작업 폴더 기준). scene_times: [(start, end)] 장면 구간.
    transitions[i]: i번째 장면으로 들어오는 전환 이름('cut' 포함). 클립 i 는 앞뒤로 T/2 씩 여유가 있어야 한다(cut 은 0)."""
    n = 0 if joined else len(clips)
    args, fc = [], []
    if joined:
        # 장면·전환 클립을 미리 프레임 단위로 나눠 두었으므로 목록대로 차례로 읽기만 한다.
        # (전환 효과를 영상 전체에 걸어 합치던 방식보다 2배 가까이 빠르고 메모리도 적게 쓴다)
        args += ["-f", "concat", "-safe", "0", "-i", joined]
        fc.append("[0:v]setpts=N/" + str(fps) + "/TB[vcat]")
        n = 1
    for c in ([] if joined else clips):
        # 장면 클립 수십 개를 한꺼번에 여는데, 클립마다 코어 수만큼 해독 스레드를 띄우면 메모리가 몇 GB 로 불어난다.
        # 장면 클립은 한 번에 한 장면씩만 쓰이므로 해독 스레드 1개면 충분하다 (36개 기준 2.1GB → 0.8GB, 속도 같음)
        args += ["-threads", "1", "-i", c]
    vidx = n
    # 영상 이어 붙이기
    if joined:
        pass
    elif n == 1:
        fc.append("[0:v]null[vcat]")
    elif all(t == "cut" for t in transitions[1:]):
        fc.append("".join(f"[{i}:v]" for i in range(n)) + f"concat=n={n}:v=1:a=0[vcat]")
    else:
        prev = "[0:v]"
        for i in range(1, n):
            t = transitions[i]
            d = trans_dur if t != "cut" else 0.04
            name = "fade" if t == "cut" else t
            off = scene_times[i][0] - d / 2
            label = f"[x{i}]" if i < n - 1 else "[vcat]"
            fc.append(f"{prev}[{i}:v]xfade=transition={name}:duration={d:.3f}:offset={off:.3f}{label}")
            prev = label
    vlast = "[vcat]"
    if ass:
        fd = f":fontsdir={fontsdir}" if fontsdir else ""
        fc.append(f"{vlast}ass={ass}{fd}[vsub]")
        vlast = "[vsub]"
    if logo:
        lc = logo_cfg or {}
        lw = int(w * float(lc.get("scale", 0.12)))
        op = float(lc.get("opacity", 0.9))
        x = f"(W-w)*{float(lc.get('x', 0.96)):.3f}"
        y = f"(H-h)*{float(lc.get('y', 0.04)):.3f}"
        args += ["-i", logo]
        fc.append(f"[{vidx}:v]scale={lw}:-1,format=rgba,colorchannelmixer=aa={op:.2f}[lg]")
        fc.append(f"{vlast}[lg]overlay=x='{x}':y='{y}'[vlogo]")
        vlast = "[vlogo]"
        vidx += 1
    fc.append(f"{vlast}format=yuv420p[vout]")
    # 소리
    args += ["-i", narration]
    nidx = vidx
    vidx += 1
    if bgm:
        bc = bgm_cfg or {}
        args += ["-stream_loop", "-1", "-i", bgm]
        bidx = vidx
        vol = float(bc.get("volume", 0.25))
        fc.append(f"[{nidx}:a]aformat=sample_rates=44100:channel_layouts=stereo,asplit=2[nar][sc]")
        fc.append(f"[{bidx}:a]aformat=sample_rates=44100:channel_layouts=stereo,volume={vol:.2f}[bg0]")
        if bc.get("duck", True):
            fc.append("[bg0][sc]sidechaincompress=threshold=0.03:ratio=10:attack=15:release=450:makeup=1[bg1]")
        else:
            fc.append("[sc]anullsink;[bg0]anull[bg1]")
        fade_st = max(0, (total or 0) - 3)
        fc.append(f"[bg1]afade=t=in:d=1.5,afade=t=out:st={fade_st:.2f}:d=3[bg2]")
        fc.append("[nar][bg2]amix=inputs=2:duration=first:normalize=0[amix]")
        fc.append("[amix]loudnorm=I=-14:TP=-1.5:LRA=11[aout]")
    else:
        fc.append(f"[{nidx}:a]aformat=sample_rates=44100:channel_layouts=stereo,loudnorm=I=-14:TP=-1.5:LRA=11[aout]")
    script = Path(workdir) / "filter.txt"
    script.write_text(";\n".join(fc), encoding="utf-8")
    new_style = ffmpeg_major() >= 7
    args += (["-/filter_complex", "filter.txt"] if new_style else ["-filter_complex_script", "filter.txt"])
    venc = list(encoder or CPU_ENCODER[1])
    tail = ["-r", str(fps), "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]
    if total:
        tail += ["-t", f"{total:.3f}"]
    tail.append(out)
    head = args + ["-map", "[vout]", "-map", "[aout]"]
    try:
        run(head + venc + tail, cwd=workdir, progress=progress)
    except RenderError as e:
        if "Unrecognized option" in str(e) or "Option not found" in str(e):
            # 버전 판단이 틀렸을 때를 대비해 반대 방식으로 한 번 더 시도한다
            i = head.index("-/filter_complex" if new_style else "-filter_complex_script")
            head[i] = "-filter_complex_script" if new_style else "-/filter_complex"
            run(head + venc + tail, cwd=workdir, progress=progress)
        elif venc != CPU_ENCODER[1]:
            # 그래픽카드 인코더가 도중에 실패하면 CPU 로 다시 만든다
            run(head + CPU_ENCODER[1] + tail, cwd=workdir, progress=progress)
        else:
            raise


# ---------------- 썸네일 ----------------

THUMB_THEMES = [
    {"name": "노랑 강조", "color": "#FFE400", "border": "#000000", "box": None},
    {"name": "흰 글자 빨간 띠", "color": "#FFFFFF", "border": "#000000", "box": "#E11D48"},
    {"name": "흰 글자 검정 띠", "color": "#FFFFFF", "border": "#000000", "box": "#000000"},
]


def thumbnail(workdir, src_rel, out_rel, text, font_rel, theme, w=1280, h=720):
    lines = text.split("\n") if "\n" in text else _wrap(text, 9)
    lines = lines[:3]
    fs = int(h * (0.2 if len(lines) == 1 else 0.16 if len(lines) == 2 else 0.13))
    filters = [f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}",
               "eq=contrast=1.08:saturation=1.15", "drawbox=x=0:y=ih*0.45:w=iw:h=ih*0.55:color=black@0.35:t=fill"]
    total_h = len(lines) * fs * 1.15
    for i, line in enumerate(lines):
        tf = _dt_text(workdir, f"_th_{i}.txt", line)
        y = f"h-{total_h + h * 0.07:.0f}+{i * fs * 1.15:.0f}"
        box = f":box=1:boxcolor={theme['box']}@0.95:boxborderw={int(fs * 0.18)}" if theme.get("box") else ""
        filters.append(f"drawtext=expansion=none:fontfile={font_rel}:textfile={tf}:fontsize={fs}:fontcolor={theme['color']}:"
                       f"borderw={max(3, fs // 14)}:bordercolor={theme['border']}:x=(w-text_w)/2:y={y}{box}")
    run(["-i", src_rel, "-vf", ",".join(filters), "-frames:v", "1", "-q:v", "2", out_rel], cwd=workdir)
