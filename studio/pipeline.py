"""제작 단계별 작업. 각 함수는 project(dict)와 그 폴더를 받아 결과를 project 에 기록한다.

단계: 기사 가져오기 -> 대본 -> 점검/사실 대조 -> 번역 -> 음성 -> 스토리보드 -> 이미지 -> 영상 -> 쇼츠 -> 썸네일 -> 업로드 정보
"""
import concurrent.futures as cf
import hashlib
import html
import json
import os
import random
import re
import shutil
import time
import urllib.request
import zipfile
from pathlib import Path

import ai
import prompts
import render
import textutil


class Cancelled(Exception):
    pass


class Ctx:
    """진행 상황 보고와 취소 확인."""

    def __init__(self, report=None, cancelled=None):
        self.report = report or (lambda **kw: None)
        self.cancelled = cancelled or (lambda: False)

    def check(self):
        if self.cancelled():
            raise Cancelled()


# ---------------- 기본값 ----------------

# 쇼츠 끝에 띄우는 안내 문구 (휴대폰 쇼츠 화면 아래쪽의 '관련 동영상' 버튼으로 롱폼에 오게)
SHORTS_CTA_TEXT = "전체 영상은 아래 버튼에서"   # 버튼형(기본)
BIG_CTA_TEXT = "전체 영상 보기\n▼ 아래 링크 클릭"  # 큰 글자형
OLD_CTA_TEXTS = ("전체 이야기는\n▼ 아래 버튼에서",)

DEFAULT_VOICE = {"provider": "", "id": "", "name": "", "speed": 1.0, "style": "", "trim": True,
                 "compress": True, "min_silence": 0.5, "keep_silence": 0.3, "silence_db": -50,
                 "gap": 0.25, "para_gap": 0.6, "dictionary": "", "numbers": True}
DEFAULT_SUB = {"font_file": "", "font_family": "", "size": 17, "color": "#ffffff", "accent": "#ffd400",
               "highlight_numbers": True, "box": True, "box_color": "#000000", "box_opacity": 0.6, "box_pad": 1.5,
               "outline": 1.5, "outline_color": "#000000", "bold": True, "position": "bottom", "margin": 0.08,
               "angle": 0, "max_chars": 25}
DEFAULT_VIDEO = {"resolution": "1920x1080", "fps": 30, "effect": "none", "strength": 0.12, "transition": "ai",
                 "trans_dur": 0.5, "subtitles": True, "fill": "freeze", "logo": "", "logo_scale": 0.12, "logo_x": 0.96,
                 "logo_y": 0.04, "logo_opacity": 0.9, "bgm": "", "bgm_volume": 0.22, "bgm_duck": True,
                 "shorts_cta": True, "shorts_cta_text": SHORTS_CTA_TEXT, "shorts_cta_sec": 4,
                 "shorts_cta_style": "badge", "shorts_cta_always": True, "shorts_cta_color": "#f07b85",
                 "shorts_speed": 1.15, "shorts_fill": "crop",
                 "shorts_cta_size": 0.13, "shorts_title_size": 0.08, "shorts_title_color": "#ffffff",
                 "shorts_title_style": "banner", "shorts_banner_color": "#f3e9d2", "shorts_banner_text": "#8b1e1e", "shorts_sub_style": "cream"}


LABEL_RE = re.compile(r"^\s*(?:\[\s*(?:주제|제목|추가\s*요청)\s*\]|(?:주제|제목)\s*[:：])\s*")


def strip_label(text):
    """붙여 넣은 글 맨 앞의 "[주제]" 같은 꼬리표를 뗀다."""
    t = str(text or "")
    while (m := LABEL_RE.match(t)) and m.end():
        t = t[m.end():]
    return t.strip()


def new_project(name, category="경제"):
    name = strip_label(name)
    pid = time.strftime("%Y%m%d-%H%M%S") + "-" + hashlib.sha1(str(time.time()).encode()).hexdigest()[:4]
    return {
        "id": pid, "name": name or "새 영상", "category": category, "created": time.strftime("%Y-%m-%d %H:%M"),
        "topic": "", "source_url": "", "source_text": "", "minutes": 10, "chars": 0, "tone_note": "", "cta": "end",
        "script": "", "translations": {}, "checks": [], "factcheck": None,
        "voice": dict(DEFAULT_VOICE), "audio": None, "audio_lang": {},
        "style": {"id": "webtoon", "custom": "", "character": "", "scene_seconds": 8, "image_count": 32},
        "storyboard": None, "image_provider": "", "video": dict(DEFAULT_VIDEO), "sub": dict(DEFAULT_SUB),
        "outputs": {}, "meta": None, "langs": [],
    }


def upgrade(p):
    """예전 버전 프로젝트에 새 항목을 채운다."""
    for k, v in new_project("").items():
        p.setdefault(k, v)
    if "shorts_cta_style" not in p.get("video", {}) and isinstance(p.get("video"), dict) and p["video"]:
        # 1.3.44 전 프로젝트: 예전 기본 문구를 쓰던 곳은 새 버튼형으로, 직접 고친 문구는 큰 글자형 그대로
        txt = p["video"].get("shorts_cta_text")
        p["video"]["shorts_cta_style"] = "badge" if txt in (None, BIG_CTA_TEXT) + OLD_CTA_TEXTS else "big"
        if p["video"]["shorts_cta_style"] == "badge":
            p["video"]["shorts_cta_text"] = SHORTS_CTA_TEXT
    for key, default in (("voice", DEFAULT_VOICE), ("sub", DEFAULT_SUB), ("video", DEFAULT_VIDEO)):
        for k, v in default.items():
            p[key].setdefault(k, v)
    p["style"].setdefault("image_count", 32)  # 1.3.42: Gemini 앱 한도에 맞춰 그림 32장
    # 예전 기본 문구를 그대로 쓰던 프로젝트는 새 기본 문구로 (직접 고친 문구는 그대로 둔다)
    if p["video"].get("shorts_cta_text") in OLD_CTA_TEXTS:
        p["video"]["shorts_cta_text"] = SHORTS_CTA_TEXT if p["video"].get("shorts_cta_style") == "badge" else BIG_CTA_TEXT
    return p


# ---------------- 1. 기사 가져오기 ----------------

def fetch_article(url):
    """뉴스 기사 주소에서 제목과 본문을 뽑는다 (네이버 뉴스 등 일반 기사 페이지)."""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                                             "(KHTML, like Gecko) Chrome/130 Safari/537.36",
                                               "Accept-Language": "ko-KR,ko;q=0.9"})
    with urllib.request.urlopen(req, timeout=20) as res:
        raw = res.read()
        charset = res.headers.get_content_charset() or ""
    if not charset:
        m = re.search(rb'charset=["\']?([\w-]+)', raw[:3000])
        charset = m.group(1).decode() if m else "utf-8"
    page = raw.decode(charset, "replace")
    title = ""
    for pat in (r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)', r"<title[^>]*>(.*?)</title>"):
        m = re.search(pat, page, re.S | re.I)
        if m:
            title = html.unescape(m.group(1)).strip()
            break
    body = ""
    for pat in (r'<article[^>]*id=["\']dic_area["\'][^>]*>(.*?)</article>',  # 네이버 뉴스
                r'<div[^>]+id=["\']dic_area["\'][^>]*>(.*?)</div>\s*</div>',
                r"<article[^>]*>(.*?)</article>",
                r'<div[^>]+(?:id|class)=["\'][^"\']*(?:article_body|articleBody|article-body|news_body|newsct_article|content_area)[^"\']*["\'][^>]*>(.*?)</div>'):
        m = re.search(pat, page, re.S | re.I)
        if m and len(_strip(m.group(1))) > 200:
            body = _strip(m.group(1))
            break
    if not body:  # 마지막 수단: 긴 <p> 문단 모으기
        paras = [_strip(x) for x in re.findall(r"<p[^>]*>(.*?)</p>", page, re.S | re.I)]
        body = "\n".join(x for x in paras if len(x) > 40)
    if not body:
        m = re.search(r'<meta[^>]+(?:property|name)=["\'](?:og:)?description["\'][^>]+content=["\']([^"\']+)', page, re.I)
        body = html.unescape(m.group(1)) if m else ""
    return {"title": title, "text": body.strip()[:30000]}


def _strip(fragment):
    fragment = re.sub(r"<(script|style|figure|figcaption|em class=\"img_desc\")[^>]*>.*?</\1>", " ", fragment, flags=re.S | re.I)
    fragment = re.sub(r"<br\s*/?>|</p>|</div>", "\n", fragment, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", " ", fragment))
    lines = [re.sub(r"[ \t ]+", " ", ln).strip() for ln in text.split("\n")]
    return "\n".join(ln for ln in lines if ln)


# ---------------- 2. 대본 ----------------

def chars_for(p, cfg):
    """목표 글자 수: 직접 입력 > 선택한 음성으로 실제 잰 1분당 글자 수 > 기본 450자/분."""
    if int(p.get("chars") or 0) > 0:
        return int(p["chars"])
    cpm = (cfg.get("voice_cpm") or {}).get(voice_key(p["voice"])) or cfg.get("default_cpm") or 450
    return int(float(p.get("minutes") or 10) * cpm)


def voice_key(v):
    return f"{v.get('provider')}:{v.get('id')}:{float(v.get('speed') or 1):.2f}"


def script_prompt(p, cfg):
    return prompts.build_script(p.get("topic") or p.get("name"), p.get("source_text", ""), p.get("minutes", 10),
                                chars_for(p, cfg), p.get("category", ""), p.get("tone_note", ""), "ko", p.get("cta", "end"))


def set_script(p, text, cfg):
    p["script"] = prompts.parse_script(text)
    p["checks"] = textutil.check_script(p["script"], chars_for(p, cfg))
    p["factcheck"] = None


def run_script(p, cfg, ctx):
    if not (p.get("topic") or p.get("source_text")):
        raise ai.AiError("주제를 쓰거나 기사 링크를 가져와 주세요.")
    ctx.report(message="대본 쓰는 중 (몇 분 걸릴 수 있어요)", done=0, total=1)
    set_script(p, ai.generate_text(cfg, script_prompt(p, cfg)), cfg)


def factcheck_prompt(p):
    return prompts.build_factcheck(p["script"], p.get("source_text", ""))


def set_factcheck(p, text):
    data = prompts.extract_json(text) if isinstance(text, str) else text
    p["factcheck"] = data.get("issues", []) if isinstance(data, dict) else data


def run_factcheck(p, cfg, ctx):
    ctx.report(message="자료와 대본 대조 중", done=0, total=1)
    set_factcheck(p, ai.generate_text(cfg, factcheck_prompt(p), schema=prompts.FACT_SCHEMA, max_tokens=16000))


def apply_factcheck(p):
    """사실 대조에서 제안한 고친 문장을 대본에 반영하고, 반영한 개수를 돌려준다."""
    n, left = 0, []
    for f in p.get("factcheck") or []:
        q, fix = (f.get("quote") or "").strip(), (f.get("fix") or "").strip()
        if q and fix and q in p["script"]:
            p["script"] = p["script"].replace(q, fix, 1)
            n += 1
        else:
            left.append(f)
    p["factcheck"] = left
    return n


def run_translate(p, cfg, ctx, lang):
    ctx.report(message=f"{prompts.LANG_NAME.get(lang, lang)} 번역 중", done=0, total=1)
    p["translations"][lang] = prompts.parse_script(ai.generate_text(cfg, prompts.build_translate(p["script"], lang)))


# ---------------- 3. 음성 ----------------

def script_for(p, lang):
    return p["script"] if lang == "ko" else p["translations"].get(lang, "")


def run_voice(p, cfg, ctx, folder, lang="ko", voice=None):
    v = dict(p["voice"]) if voice is None else dict(DEFAULT_VOICE, **voice)
    if not v.get("provider"):
        raise ai.AiError("음성을 먼저 골라 주세요.")
    script = script_for(p, lang)
    if not script.strip():
        raise ai.AiError("대본이 비어 있습니다." if lang == "ko" else "먼저 번역을 만들어 주세요.")
    sents = textutil.split_sentences(script)
    adir = Path(folder) / ("audio" if lang == "ko" else f"audio_{lang}")
    raw = adir / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    speed = float(v.get("speed") or 1)
    numbers = bool(v.get("numbers", True)) and lang == "ko"
    for s in sents:
        s["tts"] = textutil.tts_text(s.get("say") or s["text"], v.get("dictionary", ""), numbers, tense=lang == "ko",
                                     auto_pause=v.get("auto_pause", True) and v.get("provider") == "azure")
    # 같은 문장·같은 음성이면 다시 만들지 않는다 (대본 일부만 고쳐도 빠르게)
    vk = voice_key(v) + "|" + (v.get("style") or "")
    jobs = []
    for i, s in enumerate(sents):
        h = hashlib.sha1((vk + "|" + s["tts"]).encode("utf-8")).hexdigest()[:16]
        s["hash"] = h
        existing = [f for f in raw.glob(h + ".*") if ai.audio_ok(f.read_bytes()[:2048] if f.stat().st_size >= 1000 else b"")]
        for bad in raw.glob(h + ".*"):
            if bad not in existing:
                _try_unlink(bad)  # 예전에 빈 소리로 저장된 파일은 버리고 다시 만든다
        if existing:
            s["raw"] = existing[0].name
        else:
            jobs.append(i)
    total = len(sents)
    ctx.report(message=f"음성 합성 중 (0/{total})", done=total - len(jobs), total=total)
    prov = v["provider"]
    if prov == "sapi":
        items = [(sents[i]["tts"], raw / (sents[i]["hash"] + ".wav")) for i in jobs]
        for k in range(0, len(items), 40):
            ctx.check()
            ai.synth_sapi_batch(items[k:k + 40], v["id"], speed)
            for i in jobs[k:k + 40]:
                sents[i]["raw"] = sents[i]["hash"] + ".wav"
            ctx.report(message=f"음성 합성 중 ({min(k + 40, len(items)) + total - len(jobs)}/{total})", done=min(k + 40, len(items)) + total - len(jobs))
    elif prov == "silent":
        for i in jobs:
            out = raw / (sents[i]["hash"] + ".wav")
            render.silent_wav(out, len(sents[i]["tts"].replace(" ", "")) / 7.5 / speed)
            sents[i]["raw"] = out.name
    else:
        done = [total - len(jobs)]
        workers = int(cfg.get("tts_workers") or 4)
        if prov == "azure":  # 무료 등급(F0)은 동시 요청이 적어 2개로 제한
            workers = min(workers, 2)

        def work(i):
            ctx.check()
            if not re.search(r"[0-9A-Za-z\uac00-\ud7a3]", sents[i]["tts"]):
                # 읽을 글자가 없는 문장(기호만 남은 줄 등)은 음성 서비스에 보내지 않고 짧은 무음으로 채운다
                out = raw / (sents[i]["hash"] + ".wav")
                render.silent_wav(out, 0.2)
                sents[i]["raw"] = out.name
                done[0] += 1
                return
            try:
                f = ai.synth_one(cfg, prov, v["id"], sents[i]["tts"], raw / sents[i]["hash"], speed, v.get("style", ""))
            except ai.AiError as e:
                raise ai.AiError(f"{i + 1}번째 문장 「{sents[i]['text'][:30]}」: {e}")
            sents[i]["raw"] = f.name
            done[0] += 1
            ctx.report(message=f"음성 합성 중 ({done[0]}/{total})", done=done[0])

        with cf.ThreadPoolExecutor(workers) as ex:
            list(ex.map(work, jobs))
    ctx.check()
    # 다듬기: 무음 자르기·압축, 속도(원래 속도 조절이 안 되는 음성만)
    ctx.report(message="음성 다듬는 중", done=0, total=total)
    clean = adir / "clean"
    if clean.exists():
        shutil.rmtree(clean)
    clean.mkdir()
    post_speed = speed if prov in ("gemini", "silent") else 1.0
    if prov == "silent":
        post_speed = 1.0
    compress = {"min": v["min_silence"], "keep": v["keep_silence"], "db": v["silence_db"]} if v.get("compress") else None
    parts, gaps = [], []
    for i, s in enumerate(sents):
        ctx.check()
        out = clean / f"{i:04d}.wav"
        render.clean_voice(raw / s["raw"], out, post_speed, trim=v.get("trim", True) and prov != "silent", compress=compress if prov != "silent" else None)
        try:
            ok = render.duration(out) > 0.05
        except Exception:
            ok = False
        if not ok:  # 무음만 있는 문장은 무음 자르기 뒤 빈 파일이 되므로 짧은 무음으로 채운다
            render.silent_wav(out, 0.2)
        parts.append(out)
        gaps.append(float(v["para_gap"]) if s["para_end"] else float(v["gap"]))
        if i % 10 == 0:
            ctx.report(done=i)
    gaps[-1] = 0.8
    times, total_sec = render.concat_audio(parts, gaps, adir / "narration.wav", adir)
    for s, (a, b) in zip(sents, times):
        s["start"], s["end"] = a, b
    audio = {"sentences": [{k: s[k] for k in ("text", "tts", "start", "end", "para_end", "section")} for s in sents],
             "narration": str((adir / "narration.wav").relative_to(folder).as_posix()), "total": total_sec,
             "voice": v, "made": time.strftime("%Y-%m-%d %H:%M"), "script_hash": hashlib.sha1(script.encode()).hexdigest()}
    if lang == "ko":
        p["audio"] = audio
        if prov != "silent":  # 이 음성의 실제 1분당 글자 수를 기억해 다음 대본 분량 계산에 쓴다
            chars = sum(len(s["text"].replace(" ", "")) for s in sents)
            cfg.setdefault("voice_cpm", {})[voice_key(v)] = round(chars / max(total_sec / 60, 0.1))
    else:
        p["audio_lang"][lang] = audio
    return audio


def length_warning(p):
    a = p.get("audio")
    if not a:
        return ""
    want = float(p.get("minutes") or 0) * 60
    got = a["total"]
    if want and abs(got - want) / want > 0.1:
        return f"요청 {want / 60:.0f}분, 실제 {got / 60:.1f}분입니다. 말하기 속도나 대본 분량으로 맞출 수 있어요."
    return ""


# ---------------- 4. 스토리보드 ----------------

def style_prompt(p):
    st = p["style"]
    base = prompts.STYLE_MAP.get(st.get("id"), prompts.STYLES[0])[4]
    return (st.get("custom") or "").strip() or base


# 사진·3D처럼 보여도 되는 화풍. 나머지(웹툰·수채·플랫 등)는 사진처럼 나오지 않게 막는다.
PHOTO_STYLES = {"cinematic", "news_photo", "pixar3d", "miniature", "cyberpunk"}
ILLUST_GUARD = "2D hand-drawn illustration, NOT a photograph, not photorealistic, no 3D render"
# 그림 화풍인데 장면 설명에 섞이면 사진 쪽으로 끌려가는 촬영 용어
_PHOTO_WORDS = re.compile(r",?\s*\b(shallow depth of field|depth of field|bokeh|photorealistic|photo-?realistic|photograph(?:ic|y)?|"
                          r"photo|DSLR|\d+\s?mm( lens)?|lens flare|cinematic lighting|film still|hyper-?realistic|realistic)\b", re.I)


def is_illustration(p):
    st = p["style"]
    return not (st.get("custom") or "").strip() and st.get("id") not in PHOTO_STYLES


# 장면에 사람이 나오는지: 사람이 없는 장면에 인물 설명을 붙이면 Gemini가 인물을 그려 넣는다
_NO_PEOPLE = re.compile(r"\b(no (one|people|person|humans?|figures?)|nobody|without (people|anyone|a person)|"
                        r"no people visible|unoccupied|deserted)\b", re.I)
_PEOPLE = re.compile(r"\b(woman|women|man|men|person|people|she|he|her|his|him|they|husband|wife|couple|child|children|"
                     r"kids?|girl|boy|technician|worker|staff|hands?|fingers?|face|faces|character|family|crowd|customer|"
                     r"elderly|grandmother|grandfather|mother|father|parents?|student|doctor|nurse|caregiver|driver|owner|"
                     r"vendors?|sellers?|merchants?|teller|cashier|clerk|farmers?|neighbou?rs?|villagers?|residents?|"
                     r"volunteers?|delivery (person|man|driver)|passers?-?by|audience|employees?|officials?|elders?|"
                     r"scholars?|examinees?|examiners?|soldiers?|guards?|servants?|helpers?|ministers?|king|queen|monks?|"
                     r"fishermen|fisherman|porters?|craftsmen|craftsman|court lad(y|ies)|musicians?|travell?ers?)\b", re.I)


def scene_has_people(sc):
    t = f"{sc.get('prompt') or ''} {sc.get('visual') or ''}"
    if _NO_PEOPLE.search(t):
        return False
    if _PEOPLE.search(sc.get("prompt") or ""):
        return True
    # 영어 설명이 없으면 한국어 설명으로 판단
    return bool(re.search(r"사람|인물|주인공|여성|남성|부부|가족|아이|손|얼굴|기사|직원|어르신|부모", sc.get("visual") or ""))


NO_PEOPLE_EN = "No people, no human figures, no hands"
# 사람 없이 물건·풍경만 있는 장면은 그림 화풍이어도 사진처럼 나오기 쉽다(케이크, 동전 등). 만화 그림이라고 한 번 더 못 박는다.
OBJECT_GUARD = "drawn as a cartoon panel like the other scenes, objects with clean outlines and flat cel colors, simple background, not a product photo"
_CHAR_NOUN = re.compile(r"\b(woman|man|girl|boy|grandmother|grandfather|lady|gentleman)\b", re.I)
_PRONOUN = {"woman": r"she|her", "girl": r"she|her", "lady": r"she|her", "grandmother": r"she|her",
            "man": r"he|his|him", "boy": r"he|his|him", "gentleman": r"he|his|him", "grandfather": r"he|his|him"}


def scene_has_character(p, sc):
    """주인공이 이 장면에 나오는지: 주인공 설명의 명사(woman 등)나 대명사가 장면 설명에 있으면 나온다고 본다.
    보일러 기사처럼 다른 사람만 나오는 장면에 주인공 설명을 붙이면 그 사람이 주인공 얼굴로 그려진다."""
    char = p["style"].get("character", "").strip()
    if not char or not scene_has_people(sc):
        return False
    m = _CHAR_NOUN.search(char)
    if not m:
        return True
    noun = m.group(1).lower()
    t = sc.get("prompt") or ""
    if re.search(rf"\b({noun}|{_PRONOUN[noun]})\b", t, re.I):
        return True
    if not t.strip():  # 영어 설명이 없으면 한국어 설명의 '주인공'으로
        return "주인공" in (sc.get("visual") or "")
    return False


def scene_text(p, sc):
    """장면 그림 설명. 그림 화풍이면 사진 촬영 용어를 뺀다."""
    t = sc.get("prompt") or sc.get("visual", "")
    if is_illustration(p):
        t = re.sub(r"\s{2,}", " ", _PHOTO_WORDS.sub("", t)).strip(" ,")
    return t


def storyboard_prompt(p):
    sents = [s["text"] for s in (p["audio"]["sentences"] if p.get("audio") else textutil.split_sentences(p["script"]))]
    total = p["audio"]["total"] if p.get("audio") else len("".join(sents)) / 7.5
    n = max(3, round(total / float(p["style"].get("scene_seconds") or 8)))
    return prompts.build_storyboard(sents, n, style_prompt(p), p["style"].get("character", ""), image_count(p))


def image_count(p):
    """그림 개수(0이면 장면마다 그림 한 장)."""
    try:
        return max(0, int(p["style"].get("image_count") or 0))
    except (TypeError, ValueError):
        return 0


def image_leader(scenes, i):
    """같은 그림을 쓰는 묶음에서 그림을 처음 보여 주는 장면 번호."""
    g = scenes[i].get("img")
    if g is None:
        return i
    return next(k for k in range(i + 1) if scenes[k].get("img") == g)


def needs_image(p, i):
    """그림을 받아야 하는 장면인가. 같은 그림을 다시 쓰는 장면은 앞 장면 그림을 자동으로 받는다."""
    scenes = p["storyboard"]["scenes"]
    sc = scenes[i]
    return not sc.get("image") and not sc.get("video") and image_leader(scenes, i) == i


def share_images(p):
    """같은 img 묶음의 장면들에 첫 장면의 그림을 넣는다. 직접 다른 그림을 넣은 장면은 그대로 둔다."""
    scenes = (p.get("storyboard") or {}).get("scenes") or []
    for i, sc in enumerate(scenes):
        if sc.get("img") is None or sc.get("video"):
            continue
        lead = scenes[image_leader(scenes, i)]
        if lead is sc or not lead.get("image"):
            continue
        if not sc.get("image") or sc.get("image") == sc.get("shared_from"):
            sc["image"] = lead["image"]
            sc["shared_from"] = lead["image"]
            sc["image_prompt_used"] = lead.get("image_prompt_used", "")


def set_storyboard(p, text):
    data = prompts.extract_json(text) if isinstance(text, str) else text
    n = len(p["audio"]["sentences"]) if p.get("audio") else len(textutil.split_sentences(p.get("script") or ""))
    if not n:
        raise ValueError("대본이 비어 있어요. 대본을 먼저 저장해 주세요.")
    sb = prompts.fix_storyboard(data, n, image_count(p))
    old = {(s["first"], s["last"]): s for s in (p.get("storyboard") or {}).get("scenes", [])}
    for s in sb["scenes"]:  # 같은 범위 장면의 그림은 이어서 쓴다
        o = old.get((s["first"], s["last"]))
        if o:
            for k in ("image", "video", "image_prompt_used"):
                if o.get(k):
                    s[k] = o[k]
    if not p["style"].get("character") and sb.get("character"):
        p["style"]["character"] = sb["character"]
    p["storyboard"] = sb


def run_storyboard(p, cfg, ctx):
    if not p.get("script"):
        raise ai.AiError("대본을 먼저 만들어 주세요.")
    ctx.report(message="장면 나누고 그림 설명 쓰는 중", done=0, total=1)
    set_storyboard(p, ai.generate_text(cfg, storyboard_prompt(p), schema=prompts.STORY_SCHEMA))


def even_storyboard(p):
    """AI 없이: 문장을 시간 기준으로 고르게 묶는다."""
    sents = p["audio"]["sentences"] if p.get("audio") else [dict(s, start=i * 4, end=i * 4 + 4) for i, s in enumerate(textutil.split_sentences(p["script"]))]
    target = float(p["style"].get("scene_seconds") or 8)
    scenes, first, t0 = [], 0, sents[0]["start"] if sents else 0
    for i, s in enumerate(sents):
        if s["end"] - t0 >= target or i == len(sents) - 1 or s.get("para_end") and s["end"] - t0 >= target * 0.6:
            text = " ".join(x["text"] for x in sents[first:i + 1])
            scenes.append({"first": first, "last": i, "visual": text[:80], "prompt": text[:300], "mood": "calm",
                           "motion": random.Random(i).choice(render.MOTIONS), "transition": "fade"})
            first, t0 = i + 1, s["end"]
    set_storyboard(p, {"character": p["style"].get("character", ""), "scenes": scenes})


def scene_times(p, lang="ko"):
    """장면별 (시작, 끝) 초. 다른 언어는 같은 장면을 그 언어 길이에 비례해 배치하고 가까운 문장 경계에 맞춘다."""
    a = p["audio"]
    sents = a["sentences"]
    scenes = p["storyboard"]["scenes"]
    starts = [0.0] + [sents[s["first"]]["start"] for s in scenes[1:]]
    ends = starts[1:] + [a["total"]]
    if lang == "ko":
        return list(zip(starts, ends))
    b = p["audio_lang"][lang]
    ratio = b["total"] / a["total"]
    bounds = [x["start"] for x in b["sentences"]]
    out_starts = [0.0]
    for st in starts[1:]:
        t = st * ratio
        snap = min(bounds, key=lambda x: abs(x - t)) if bounds else t
        out_starts.append(max(snap, out_starts[-1] + 1.0))
    out_ends = out_starts[1:] + [b["total"]]
    return list(zip(out_starts, out_ends))


# ---------------- 5. 이미지 ----------------

def image_prompt(p, scene):
    char = p["style"].get("character", "").strip()
    parts = [scene_text(p, scene)]
    if not scene_has_people(scene):
        parts.append(NO_PEOPLE_EN)
        if is_illustration(p):
            parts.append(OBJECT_GUARD)
    elif scene_has_character(p, scene):
        parts.append(f"Recurring character (keep identical): {char}")
    parts.append(f"Art style: {style_prompt(p)}" + (f", {ILLUST_GUARD}" if is_illustration(p) else ""))
    if p["style"].get("allow_text"):
        parts.append("Any visible signs, labels or handwriting must be short, correct Korean (Hangul). No captions, no watermark, no logo.")
    else:
        parts.append("No text, no letters, no captions, no watermark, no logo.")
    return ". ".join(x.strip().rstrip(".") for x in parts if x.strip()) + "."


STYLE_DIR = None  # studio.py 가 정한다 (%APPDATA%\\VideoWorkshop\\style_examples)


def style_example(style_id):
    if not STYLE_DIR or not style_id:
        return None
    found = sorted(Path(STYLE_DIR).glob(f"{style_id}.*"))
    return found[0] if found else None


def run_style_examples(cfg, ctx, ids, provider=None):
    prov = provider or cfg.get("image_provider") or ("gemini" if cfg.get("gemini_key") else "openai" if cfg.get("openai_key") else "")
    if prov not in ("gemini", "openai"):
        raise ai.AiError("예시 그림을 자동으로 만들려면 Gemini나 OpenAI 키가 필요해요. 키가 없으면 카드에 그림을 끌어다 놓으세요.")
    Path(STYLE_DIR).mkdir(parents=True, exist_ok=True)
    errors = []
    for n, sid in enumerate(ids, 1):
        ctx.check()
        ctx.report(message=f"화풍 예시 그림 만드는 중 ({n}/{len(ids)})", done=n - 1, total=len(ids))
        try:
            tmp = ai.generate_image(cfg, prov, prompts.style_sample_prompt(sid), Path(STYLE_DIR) / f"_new_{sid}", "16:9")
            for old in Path(STYLE_DIR).glob(f"{sid}.*"):
                old.unlink()
            tmp.rename(Path(STYLE_DIR) / f"{sid}{tmp.suffix}")
        except ai.AiError as e:
            errors.append(f"{prompts.STYLE_MAP[sid][2]}: {e}")
    if errors:
        raise ai.AiError(f"{len(errors)}개 실패 (나머지는 저장됨). " + " / ".join(errors[:2]))


def run_images(p, cfg, ctx, folder, only=None, provider=None, overwrite=False):
    prov = (provider or p.get("image_provider") or cfg.get("image_provider")
            or ("gemini" if cfg.get("gemini_key") else "openai" if cfg.get("openai_key") else "placeholder"))
    scenes = p["storyboard"]["scenes"]
    idxs = [i for i in (only if only is not None else range(len(scenes)))
            if only is not None or (image_leader(scenes, i) == i and (overwrite or not scenes[i].get("image")))]
    idir = Path(folder) / "images"
    idir.mkdir(exist_ok=True)
    W, H = _res(p)
    aspect = "16:9" if W >= H else "9:16"
    done, errors = [0], []
    ctx.report(message=f"이미지 만드는 중 (0/{len(idxs)})", done=0, total=len(idxs))
    font_rel = _ensure_font(p, folder) if prov == "placeholder" else None
    # 고른 화풍의 예시 그림을 기준으로 보내 그림체를 맞춘다 (직접 입력 화풍이면 쓰지 않음)
    ref = style_example(p["style"].get("id")) if p["style"].get("use_ref", True) and not (p["style"].get("custom") or "").strip() else None

    def work(i):
        ctx.check()
        sc = scenes[i]
        base = idir / f"scene_{i:03d}_{int(time.time() * 1000) % 100000}"
        try:
            if prov == "placeholder":
                name = base.name + ".png"
                render.placeholder_image(folder, f"images/{name}", sc.get("visual") or sc.get("prompt", ""), i, W // 2, H // 2, font_rel)
                f = idir / name
            else:
                f = ai.generate_image(cfg, prov, image_prompt(p, sc), base, aspect, ref_image=ref)
            old = sc.get("image")
            sc["image"] = f"images/{f.name}"
            sc["image_prompt_used"] = image_prompt(p, sc)
            if old and old != sc["image"] and not any(s.get("image") == old for s in scenes):
                (Path(folder) / old).unlink(missing_ok=True)
        except (ai.AiError, render.RenderError) as e:
            errors.append(f"장면 {i + 1}: {e}")
        done[0] += 1
        ctx.report(message=f"이미지 만드는 중 ({done[0]}/{len(idxs)})", done=done[0])

    workers = 1 if prov == "placeholder" else int(cfg.get("image_workers") or 3)
    with cf.ThreadPoolExecutor(workers) as ex:
        list(ex.map(work, idxs))
    share_images(p)
    if errors:
        raise ai.AiError(f"{len(errors)}개 실패 (나머지는 저장됨). " + " / ".join(errors[:3]))


def _aspect_word(p):
    w, h = _res(p)
    return "Wide 16:9 landscape image." if w >= h else "Tall 9:16 portrait image."


def all_prompts_text(p):
    lines = []
    for i, s in enumerate(p["storyboard"]["scenes"]):
        lines.append(f"[장면 {i + 1}] {s.get('visual', '')}\n{image_prompt(p, s)} {_aspect_word(p)}\n")
    return "\n".join(lines)


def helper_intro(p):
    """반자동 도우미: 그림 채팅 대화를 시작할 때 한 번 보내는 지시문 (그림체·인물·비율 고정)."""
    char = p["style"].get("character", "").strip()
    text = (f"지금부터 유튜브 영상에 쓸 그림을 장면마다 한 장씩 부탁할게요. 이 대화의 모든 그림은 아래 조건을 똑같이 지켜 주세요.\n"
            f"- 그림체: {style_prompt(p)}\n"
            + ("- 사진처럼 사실적인 그림이나 3D 렌더링은 안 돼요. 반드시 손으로 그린 2D 그림으로 그려 주세요.\n" if is_illustration(p) else "")
            + f"- 비율: {'가로 16:9' if _res(p)[0] >= _res(p)[1] else '세로 9:16'}\n")
    if char:
        text += f"- 반복해서 나오는 인물(외형을 항상 똑같이): {char}\n"
    text += ("- 그림 안에 글자는 짧은 한글만 써 주세요.\n" if p["style"].get("allow_text")
             else "- 그림 안에 글자, 자막, 워터마크를 넣지 마세요.\n")
    text += "이해했으면 '준비됐어요'라고만 답해 주세요. 그다음부터 장면 설명을 보내면 그림만 그려 주세요."
    return text


def helper_scene_prompt(p, i):
    """반자동 도우미: 장면마다 보내는 지시문. 대화가 길어지면 그림체를 잊으므로 매번 그림체를 다시 적는다."""
    sc = p["storyboard"]["scenes"][i]
    char = p["style"].get("character", "").strip()
    ratio = "가로 16:9" if _res(p)[0] >= _res(p)[1] else "세로 9:16"
    people = scene_has_people(sc)
    lines = [f"장면 {i + 1}: {sc.get('visual', '')}", scene_text(p, sc)]
    if not people:
        lines.append(NO_PEOPLE_EN + (f", {OBJECT_GUARD}" if is_illustration(p) else ""))
    elif scene_has_character(p, sc):
        lines.append(f"Recurring character (keep identical): {char}")
    lines.append(f"Art style: {style_prompt(p)}" + (f", {ILLUST_GUARD}" if is_illustration(p) else ""))
    lines.append(f"({ratio}, 처음과 같은 그림체" + (", 사진 말고 그림으로" if is_illustration(p) else "")
                 + (", 사람 없이" if not people else "") + ", 글자 없이 그려 주세요)")
    return "\n".join(lines)


HELPER_NEXT = "다음 장면을 그려 주세요. 처음과 같은 그림체로"


HELPER_COUNTS = (1, 3, 5)  # 그림 채팅에서 한 번에 받을 장수. 3장씩이 빠르고 순서도 잘 지켰다(사용자 확인)
HELPER_SEPARATE = "장면마다 따로따로 그림 1장씩 만들고, 여러 장면을 한 그림에 합치거나 칸을 나누지 마세요."


def helper_count(v):
    try:
        v = int(v)
    except (TypeError, ValueError):
        return 3
    return v if v in HELPER_COUNTS else 3


def helper_next(p, count=3):
    """한 번에 붙여 넣기 방식에서 그림을 받을 때마다 보내는 짧은 말. 그림체를 잊지 않게 다시 적는다."""
    tail = (", 손으로 그린 2D 그림으로(사진 아님)" if is_illustration(p) else "") + ", 그림 안에 글자 없이."
    if count == 1:
        return HELPER_NEXT + tail
    return (f"목록의 다음 장면 {count}개를 순서대로 이어서 그려 주세요. 남은 장면이 {count}개보다 적으면 남은 만큼만 그려 주세요. "
            f"{HELPER_SEPARATE} 처음과 같은 그림체로{tail}")


def helper_batch(p, start=0, count=3):
    """반자동 도우미: 빈 장면 전체를 한 번에 붙여 넣는 지시문. 그다음부터는 '다음'만 보내면 된다.
    그림은 내려받은 순서대로 빈 장면에 들어가므로 목록도 같은 순서(start부터, 빈 장면만)로 만든다."""
    scenes = p["storyboard"]["scenes"]
    n = len(scenes)
    order = [(start + k) % n for k in range(n)]
    todo = [i for i in order if needs_image(p, i)]
    if not todo:
        return "모든 장면에 그림이 들어갔어요."
    char = p["style"].get("character", "").strip()
    ratio = "가로 16:9" if _res(p)[0] >= _res(p)[1] else "세로 9:16"
    illu = is_illustration(p)
    head = [f"유튜브 영상에 쓸 그림 {len(todo)}장을 아래 목록 순서대로 그려 주세요.",
            *(["- 한 번에 한 장만 그려 주세요. 제가 '다음'이라고 하면 목록의 다음 장면을 그려 주세요."] if count == 1 else
              [f"- 한 번에 {count}장씩, 목록 순서대로 이어서 그려 주세요. 제가 '다음'이라고 하면 그다음 장면 {count}개를 그려 주세요.",
               f"- {HELPER_SEPARATE}"]),
            "- 그림을 보낼 때 " + ("답글 첫 줄에" if count == 1 else "그림마다 바로 위에") + " '장면 번호'만 적어 주세요. 그림 안에는 번호나 글자를 넣지 마세요.",
            f"- 모든 그림의 그림체: {style_prompt(p)}" + (f", {ILLUST_GUARD}" if illu else ""),
            f"- 비율: {ratio}"]
    if illu:
        head.append("- 사람 없이 물건이나 풍경만 있는 장면도 사진처럼 그리지 말고, 다른 장면과 같은 만화 그림으로 그려 주세요.")
    if char:
        head.append(f"- 반복해서 나오는 인물(외형을 항상 똑같이, '주인공'이라고 적힌 장면에만): {char}")
    head.append("- 그림 안에 글자, 자막, 워터마크를 넣지 마세요." if not p["style"].get("allow_text")
                else "- 그림 안의 글자는 짧은 한글만 써 주세요.")
    head.append("")
    head.append("장면 목록")
    body = []
    for i in todo:
        sc = scenes[i]
        line = f"[장면 {i + 1}] {sc.get('visual', '')}\n{scene_text(p, sc)}"
        if not scene_has_people(sc):
            line += f"\n{NO_PEOPLE_EN}" + (f", {OBJECT_GUARD}" if illu else "")
        elif char and scene_has_character(p, sc):
            line += "\n주인공이 나오는 장면"
        body.append(line)
    first = todo[:count]
    now = (f"[장면 {first[0] + 1}]부터" if len(first) == 1 else
           ", ".join(f"[장면 {i + 1}]" for i in first) + f" 그림 {len(first)}장을 따로따로")
    return "\n".join(head) + "\n" + "\n\n".join(body) + f"\n\n이해했으면 바로 {now} 그려 주세요."


# ---------------- 6. 영상 ----------------

TRANS_CYCLE = ["fade", "dissolve", "slideleft", "smoothleft", "wipeleft", "circleopen", "fadeblack", "zoomin", "slideright"]


def _clip_ok(path, dur):
    """클립 길이가 장면 길이만큼 되는지. 짧으면 합친 영상이 그 지점에서 멈추고 자막도 사라진다."""
    try:
        return render.duration(path) >= dur - 0.25
    except Exception:
        return False


def _try_unlink(path):
    """쓰지 않는 옛 파일 지우기. 윈도우에서 다른 프로그램(백신, 이전 작업의 FFmpeg 등)이 붙잡고 있으면
    지우지 못하는데(WinError 32), 그건 작업 실패가 아니니 건너뛰고 다음에 다시 지운다."""
    try:
        Path(path).unlink()
    except OSError:
        pass


def _res(p, shorts=False):
    if shorts:
        return 1080, 1920
    w, h = (p["video"].get("resolution") or "1920x1080").split("x")
    return int(w), int(h)


def _ensure_font(p, folder):
    """자막·썸네일 글꼴을 프로젝트 fonts 폴더에 복사하고 상대 경로를 돌려준다."""
    sub = p["sub"]
    src = sub.get("font_file")
    if not src or not Path(src).exists():
        f = render.default_font()
        if not f:
            raise render.RenderError("한글 글꼴을 찾지 못했습니다. 영상 단계에서 글꼴 파일을 올려 주세요.")
        src, sub["font_file"], sub["font_family"] = f["file"], f["file"], f["family"]
    if not sub.get("font_family"):
        sub["font_family"] = render.font_family(src)
    fdir = Path(folder) / "fonts"
    fdir.mkdir(exist_ok=True)
    for old in fdir.iterdir():
        if old.name != Path(src).name:
            _try_unlink(old)
    dst = fdir / Path(src).name
    if not dst.exists():
        shutil.copy2(src, dst)
    # drawtext 는 경로의 공백·한글을 피하려고 짧은 이름 사본을 쓴다
    simple = fdir / ("font" + Path(src).suffix.lower())
    if not simple.exists():
        shutil.copy2(src, simple)
    return f"fonts/{simple.name}"


FONT_DIR = Path(__file__).resolve().parent / "ui" / "fonts"
# 굵기만 다른 같은 이름 글꼴은 고유 이름으로 불러야 굵은 파일이 쓰인다 (이름만 쓰면 다른 글꼴로 바뀜)
FONT_FAMILY_FIX = {"NanumGothic-ExtraBold.ttf": "NanumGothicExtraBold"}
SHORTS_FONT_DEFAULTS = {"shorts_title_font": "BlackHanSans-Regular.ttf", "shorts_sub_font": "NanumGothic-ExtraBold.ttf"}


def _shorts_sub_scale(vcfg):
    """쇼츠 자막은 롱폼 자막 크기의 몇 배로 (기본 1.45배)."""
    v = float(vcfg.get("shorts_sub_scale") or 1.45)
    if abs(v - 1.8) < 1e-6:  # 1.3.54~55 기본값으로 저장된 값은 새 기본값(20% 작게)으로
        v = 1.45
    return min(max(v, 1.0), 2.4)


def _bundled_font(name, dst_dir):
    """프로그램에 들어 있는 글꼴 파일을 dst_dir 에 복사하고 글꼴 이름을 돌려준다. 없거나 '' 이면 None."""
    name = Path(str(name or "")).name
    src = FONT_DIR / name
    if not name or not src.exists():
        return None
    Path(dst_dir).mkdir(parents=True, exist_ok=True)
    if not (Path(dst_dir) / name).exists():
        shutil.copy2(src, Path(dst_dir) / name)
    if name in FONT_FAMILY_FIX:
        return FONT_FAMILY_FIX[name]
    try:
        return render.font_family(str(src))
    except Exception:
        return None


def cues_for(sentences, max_chars, t_from=0.0, t_to=None, slack=6):
    cues = []
    for s in sentences:
        if t_to is not None and (s["end"] <= t_from or s["start"] >= t_to):
            continue
        chunks = textutil.subtitle_chunks(s["text"], int(max_chars), slack)
        total = sum(len(c) for c in chunks) or 1
        t = s["start"]
        span = s["end"] - s["start"]
        for c in chunks:
            d = span * len(c) / total
            cues.append((round(t - t_from, 3), round(t + d - t_from, 3), c))
            t += d
    return cues


def _motion(p, i, sc):
    mode = p["video"].get("effect", "none")
    if mode == "none":
        return "still"
    if mode == "kenburns":
        return "zoom_in"
    if mode == "random":
        return random.Random(i * 7919).choice(render.MOTIONS)
    return sc.get("motion") or "zoom_in"


def _transition(p, i, sc):
    mode = p["video"].get("transition", "ai")
    if i == 0 or mode == "cut":
        return "cut"
    if mode == "fade":
        return "fade"
    if mode == "varied":
        return TRANS_CYCLE[i % len(TRANS_CYCLE)]
    t = sc.get("transition") or "fade"
    return t if t in ("cut",) + tuple(TRANS_CYCLE) or t in ("dissolve",) else "fade"


def run_render(p, cfg, ctx, folder, lang="ko", shorts=False):
    folder = Path(folder)
    t_all = time.time()
    tm = {}
    if not p.get("audio"):
        raise ai.AiError("음성을 먼저 만들어 주세요.")
    if not p.get("storyboard"):
        raise ai.AiError("스토리보드를 먼저 만들어 주세요.")
    if lang != "ko" and lang not in p["audio_lang"]:
        raise ai.AiError("이 언어의 음성을 먼저 만들어 주세요.")
    vcfg, scfg = p["video"], dict(p["sub"])
    W, H = _res(p, shorts)
    fps = int(vcfg.get("fps") or 30)
    audio = p["audio"] if lang == "ko" else p["audio_lang"][lang]
    times = scene_times(p, lang)
    scenes = p["storyboard"]["scenes"]
    t_from, t_to = 0.0, audio["total"]
    # 쇼츠는 다 만든 뒤 speed 배로 빠르게 한다(목소리 높이는 그대로). 그래서 원래 시간으로는 더 긴 구간을 쓸 수 있다.
    speed = min(max(float(vcfg.get("shorts_speed") or 1.0), 1.0), 1.5) if shorts else 1.0
    if shorts:
        rng = shorts_range(p)
        sents = audio["sentences"]
        if lang == "ko" and "first" in rng:
            a, b = max(0, int(rng["first"])), min(len(sents) - 1, int(rng["last"]))
        else:
            a, b = 0, 0
            while b + 1 < len(sents) and sents[b + 1]["end"] - sents[a]["start"] <= 58 * speed:
                b += 1
        t_from, t_to = sents[a]["start"], min(sents[b]["end"] + 0.6, sents[a]["start"] + 59.5 * speed)
    # 이 구간에 걸치는 장면만, 경계를 구간에 맞게 자른다
    # 쇼츠 화면: crop = 가로 그림의 가운데를 잘라 9:16 화면을 꽉 채움(기본), blur = 그림 전체를 가운데 두고 위아래 흐린 배경
    vblur = H > W and not (shorts and vcfg.get("shorts_fill", "crop") == "crop")
    picked = [(i, max(s, t_from) - t_from, min(e, t_to) - t_from) for i, (s, e) in enumerate(times) if e > t_from and s < t_to]
    total = t_to - t_from
    work = folder / ("build_shorts" if shorts else f"build_{lang}")
    cdir = work / "clips"
    cdir.mkdir(parents=True, exist_ok=True)
    font_rel = _ensure_font(p, folder)
    T = float(vcfg.get("trans_dur") or 0.5)
    trans = [_transition(p, k, scenes[i]) for k, (i, _, _) in enumerate(picked)]
    all_cut = all(t == "cut" for t in trans[1:])
    clips, used, todo = [], set(), []
    # 프레임 단위로 나눈다: 장면 k 는 [F[k], F[k+1]) 프레임. 장면 k 로 들어오는 전환은 D[k] 프레임이고
    # 경계 앞뒤로 반씩 걸친다. 각 장면 클립 = 들어오는 전환 + 몸통 + 나가는 전환 (+ 여유).
    n = len(picked)
    F = [int(round(s * fps)) for _, s, _ in picked] + [int(round(total * fps))]
    L = [max(F[k + 1] - F[k], 1) for k in range(n)]
    D = [0] * (n + 1)
    for k in range(1, n):
        if not all_cut and trans[k] != "cut":
            D[k] = max(0, min(int(round(T * fps)), L[k - 1] // 2, L[k] // 2))
    half = [d // 2 for d in D]
    body = [max(L[k] - (D[k] - half[k]) - half[k + 1], 1) for k in range(n)]
    ctx.report(message=f"장면 클립 준비 중 (0/{len(picked)})", done=0, total=len(picked) + 1)
    for k, (i, s, e) in enumerate(picked):
        ctx.check()
        sc = scenes[i]
        # 영상 파일 장면은 프레임 수가 조금 모자랄 수 있어 뒤에 1초 여유를 둔다(여유분은 화면에 안 나온다)
        nfr = D[k] + body[k] + D[k + 1] + (fps if k < n - 1 else 0)
        dur = nfr / fps
        src, is_video = None, False
        if sc.get("video") and (folder / sc["video"]).exists():
            src, is_video = folder / sc["video"], True
        elif sc.get("image") and (folder / sc["image"]).exists():
            src = folder / sc["image"]
        else:
            ph = f"images/_auto_{i:03d}.png"
            if not (folder / ph).exists():
                render.placeholder_image(folder, ph, sc.get("visual") or "", i, W // 2, H // 2, font_rel)
            src = folder / ph
        motion = _motion(p, i, sc)
        key = hashlib.sha1(json.dumps([str(src), src.stat().st_mtime, nfr, D[k], motion, W, H, fps, is_video,
                                       vcfg.get("fill"), vcfg.get("strength"), shorts, vblur, render.MOTION_VERSION]).encode()).hexdigest()[:12]
        name = f"c{i:03d}_{key}.mp4"
        used.add(name)
        if (cdir / name).exists() and not _clip_ok(cdir / name, dur):
            _try_unlink(cdir / name)  # 이전에 도중에 끊겨 짧게 남은 클립은 버리고 다시 만든다
        if not (cdir / name).exists():  # 바뀐 장면만 다시 만든다
            todo.append((str(src), name, dur, motion, is_video, D[k]))
        clips.append(f"clips/{name}")
    # 장면 클립은 화면 효과(zoompan)가 한 코어만 쓰므로 여러 개를 동시에 만든다
    made = [len(picked) - len(todo)]
    ctx.report(message=f"장면 클립 만드는 중 ({made[0]}/{len(picked)})", done=made[0])

    def make_clip(job):
        ctx.check()
        src, name, dur, motion, is_video, kf = job
        # 임시 이름으로 만든 뒤 다 되면 바꾼다. 도중에 끄면 반쪽 클립이 완성본으로 남아 다음에 재사용되지 않게
        part = cdir / (Path(name).stem + ".part.mp4")
        render.scene_clip(src, str(part), dur, motion, W, H, fps, is_video, vcfg.get("fill", "freeze"),
                          vertical_blur=vblur, workdir=cdir, strength=float(vcfg.get("strength") or 0.12), keyframes=[kf])
        if not _clip_ok(part, dur):
            _try_unlink(part)
            raise render.RenderError(f"{name[1:4].lstrip('0') or '0'}번째 장면 클립이 제대로 만들어지지 않았습니다. 그 장면 그림을 다시 넣어 보세요.")
        os.replace(part, cdir / name)

    # CPU 코어 수만큼 동시에 만들 때 가장 빠르다(4코어 측정: 2개씩보다 1.3배)
    # 단, 코어 하나는 다른 프로그램 몫으로 남기고 최대 6개까지 (메모리를 지나치게 잡지 않게)
    cpus = os.cpu_count() or 2
    workers = max(1, min(int(cfg.get("render_workers") or max(cpus - 1, 1)), 6))
    # 1.3.45 에서 클립 하나당 2스레드로 묶었더니 코어가 많은 PC에서는 절반 넘게 놀았다(8코어 16스레드면 12스레드만 씀).
    # 남는 코어를 동시 작업끼리 나눠 쓴다. 메모리는 최종 합치기가 입력 하나만 열게 바뀌어 걱정 없다.
    render.CLIP_THREADS = max(2, min(cpus // workers, 8))
    t_clip = time.time()
    with cf.ThreadPoolExecutor(workers) as ex:
        futs = [ex.submit(make_clip, j) for j in todo]
        try:
            for fu in cf.as_completed(futs):
                fu.result()
                made[0] += 1
                ctx.report(message=f"장면 클립 만드는 중 ({made[0]}/{len(picked)})", done=made[0])
        except BaseException:
            for fu in futs:
                fu.cancel()
            raise
    tm["clips"] = round(time.time() - t_clip)
    tm["clips_made"] = len(todo)
    for old in cdir.glob("*.mp4"):
        if old.name not in used:
            _try_unlink(old)
    # 전환 구간만 따로 짧게 만든다(장면 사이 0.5초씩). 나머지는 장면 클립을 그대로 이어 붙인다.
    tdir = work / "trans"
    shutil.rmtree(tdir, ignore_errors=True)
    tdir.mkdir(parents=True, exist_ok=True)
    tjobs = [k for k in range(1, n) if D[k]]
    if tjobs:
        ctx.report(message=f"장면 전환 만드는 중 ({len(tjobs)}곳)")

    def make_trans(k):
        ctx.check()
        render.transition_clip(clips[k - 1], D[k - 1] + body[k - 1], clips[k], D[k], trans[k],
                               f"trans/t{k:03d}.mp4", fps, cwd=work)

    t_tr = time.time()
    with cf.ThreadPoolExecutor(workers) as ex:
        for fu in [ex.submit(make_trans, k) for k in tjobs]:
            fu.result()
    tm["trans"] = round(time.time() - t_tr)
    parts = []
    for k in range(n):
        if D[k]:
            parts.append((f"trans/t{k:03d}.mp4", 0, None))
        parts.append((clips[k], D[k], D[k] + body[k]))
    render.write_join_list(work / "join.txt", parts, fps)
    # 소리: 구간 잘라내기
    nar = folder / audio["narration"]
    if shorts:
        render.run(["-ss", f"{t_from:.3f}", "-t", f"{total:.3f}", "-i", nar, "-c:a", "pcm_s16le", work / "narration.wav"])
    else:
        shutil.copy2(nar, work / "narration.wav")
    # 자막
    ass = None
    if shorts:
        # 쇼츠는 세로 화면이라 폭이 좁고 자막 글자가 1.5배 커진다. 한 줄이 화면 밖으로 나가지 않게
        # 글자 크기로 한 줄 글자 수를 계산하고, 마지막 짧은 조각을 붙이느라 한도를 넘기지도 않는다.
        sub_px = float(scfg.get("size", 17)) * 3.2 * (W / 1080) * _shorts_sub_scale(vcfg)
        per = max(6, min(int(scfg.get("max_chars", 25)), int(W * 0.84 / (sub_px * 0.95))))
        cues = cues_for(audio["sentences"], per, t_from, t_to, slack=0)
    else:
        cues = cues_for(audio["sentences"], scfg.get("max_chars", 25), t_from, t_to)
    cta = None
    if shorts and vcfg.get("shorts_cta", True) and str(vcfg.get("shorts_cta_text", "")).strip():
        sec = min(max(float(vcfg.get("shorts_cta_sec") or 4), 1.0) * speed, max(total - 1, 1.0))
        badge = vcfg.get("shorts_cta_style", "badge") == "badge"
        start = 0.0 if badge and vcfg.get("shorts_cta_always", True) else max(total - sec, 0)
        cta = (str(vcfg["shorts_cta_text"]).strip(), start, total)
    if vcfg.get("subtitles", True) or cta:
        title = None
        if not vcfg.get("subtitles", True):
            cues_ass = []
        else:
            cues_ass = cues
        if shorts:
            badge = vcfg.get("shorts_cta_style", "badge") == "badge" and cta
            scfg.update(wrap_style=0, position="bottom", size=float(scfg.get("size", 17)) * _shorts_sub_scale(vcfg), margin=0.30 if badge else 0.26,
                        cta_style="badge" if badge else "big", cta_color=vcfg.get("shorts_cta_color") or "#f07b85")
            title = strip_label(shorts_range(p).get("title") or p.get("name", ""))
            tsize = min(max(float(vcfg.get("shorts_title_size") or 0.08), 0.05), 0.12)
            # 글자가 클수록 한 줄에 적게. 3줄을 넘으면 넘치지 않게 글자를 줄인다(제목이 잘리지 않게).
            while True:
                per_line = max(6, int(0.88 / tsize))
                chunks = textutil.subtitle_chunks(title, per_line)
                if len(chunks) <= 3 or tsize <= 0.05:
                    break
                tsize -= 0.005
            title = "\n".join(chunks[:4])
            scfg.update(title_size=tsize, title_color=vcfg.get("shorts_title_color") or "#ffffff",
                        cta_size=float(vcfg.get("shorts_cta_size") or 0.13))
            if vcfg.get("shorts_title_style", "banner") == "banner":
                # 위쪽 크림색 띠 + 진한 붉은 글자 (사극 쇼츠에서 많이 쓰는 모양)
                scfg.update(title_banner=vcfg.get("shorts_banner_color") or "#f3e9d2",
                            title_color=vcfg.get("shorts_banner_text") or "#8b1e1e")
            if vcfg.get("shorts_sub_style", "cream") == "cream":
                # 자막도 크림색 상자에 진한 글자
                scfg.update(box=True, box_shape="pill", box_color=vcfg.get("shorts_banner_color") or "#f3e9d2", box_opacity=0.95,
                            color="#2b1d14", accent=vcfg.get("shorts_banner_text") or "#8b1e1e")
        if (fdir := folder / "fonts").exists():
            shutil.copytree(fdir, work / "fonts", dirs_exist_ok=True)
        if shorts:
            # 쇼츠 전용 글꼴(제목·자막). 프로그램에 들어 있는 글꼴을 작업 폴더에 넣고 이름으로 쓴다.
            for key, style_key in (("shorts_title_font", "title_font"), ("shorts_sub_font", "font_family")):
                fam = _bundled_font(vcfg.get(key, SHORTS_FONT_DEFAULTS[key]), work / "fonts")
                if fam:
                    scfg[style_key] = fam
        render.write_ass(work / "subs.ass", cues_ass, scfg, W, H, title=title, title_end=total, cta=cta)
        ass = "subs.ass"
    logo = bgm = None
    if vcfg.get("logo") and (folder / vcfg["logo"]).exists():
        shutil.copy2(folder / vcfg["logo"], work / ("logo" + Path(vcfg["logo"]).suffix))
        logo = "logo" + Path(vcfg["logo"]).suffix
    if vcfg.get("bgm") and (folder / vcfg["bgm"]).exists():
        shutil.copy2(folder / vcfg["bgm"], work / ("bgm" + Path(vcfg["bgm"]).suffix))
        bgm = "bgm" + Path(vcfg["bgm"]).suffix
    out_dir = folder / "out"
    out_dir.mkdir(exist_ok=True)
    stem = "shorts" if shorts else ("video" if lang == "ko" else f"video_{lang}")
    out_tmp = f"{stem}.tmp.mp4"
    enc_name, enc_args, _ = render.pick_encoder(cfg.get("video_encoder") or "auto")
    ctx.report(message=f"최종 영상 합치는 중 (0%, {enc_name})", done=len(picked), total=len(picked) + 1)
    t0 = time.time()

    def prog(sec):
        ctx.check()
        frac = min(0.99, sec / max(total, 1))
        left = ""
        if sec >= total * 0.995:
            # 다 만든 뒤 파일 앞쪽으로 색인을 옮기는 마무리(faststart)는 진행 표시 없이 몇 분 걸릴 수 있다
            ctx.report(message=f"최종 영상 마무리 중 (파일 정리, 몇 분 걸릴 수 있어요 · {enc_name})")
            return
        if frac > 0.03:  # 지금 속도로 남은 시간 어림
            m = int((time.time() - t0) * (1 - frac) / frac / 60 + 0.5)
            left = f", 약 {m}분 남음" if m >= 1 else ", 1분 안에 끝나요"
        ctx.report(message=f"최종 영상 합치는 중 ({int(frac * 100)}%, {enc_name}{left})")

    render.final_render(work, clips, [(s, e) for _, s, e in picked], trans, "narration.wav", out_tmp, W, H, fps, T,
                        ass=ass, fontsdir="fonts" if ass else None, logo=logo,
                        logo_cfg={"scale": vcfg["logo_scale"], "x": vcfg["logo_x"], "y": vcfg["logo_y"], "opacity": vcfg["logo_opacity"]},
                        bgm=bgm, bgm_cfg={"volume": vcfg["bgm_volume"], "duck": vcfg["bgm_duck"]}, total=total, progress=prog,
                        encoder=enc_args, joined="join.txt")
    tm["final"] = round(time.time() - t0)
    final = out_dir / f"{stem}.mp4"
    if speed > 1.001:
        ctx.report(message=f"쇼츠 속도 {speed:.2f}배로 맞추는 중")
        fast = f"{stem}.fast.mp4"
        render.speed_up(out_tmp, fast, speed, fps, enc_args, cwd=work)
        (work / out_tmp).unlink()
        out_tmp = fast
        cues = [(s / speed, e / speed, t) for s, e, t in cues]
        total = total / speed
    shutil.move(str(work / out_tmp), final)
    render.write_srt(out_dir / f"{stem}.srt", cues)
    p["outputs"][stem] = {"file": f"out/{stem}.mp4", "srt": f"out/{stem}.srt", "made": time.strftime("%Y-%m-%d %H:%M"),
                          "seconds": round(total, 1), "size": final.stat().st_size,
                          # 어디서 오래 걸렸는지 보려고 단계별 시간을 남긴다(초)
                          "timing": dict(tm, total=round(time.time() - t_all), encoder=enc_name, cpus=cpus, workers=workers)}


# ---------------- 7. 업로드 준비 ----------------

def chapters(p):
    a = p.get("audio")
    if not a:
        return []
    out, last = [], None
    for s in a["sentences"]:
        sec = s.get("section") or ""
        if sec != last:
            if not out and s["start"] > 0.5:  # 소제목 앞 도입부
                out.append((0.0, "인트로"))
            out.append((0.0 if not out else s["start"], sec or "인트로"))
            last = sec
    return out


def fmt_time(t):
    t = int(t)
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60:02d}:{t % 60:02d}"


def meta_prompt(p):
    sents = [s["text"] for s in p["audio"]["sentences"]] if p.get("audio") else [s["text"] for s in textutil.split_sentences(p["script"])]
    return prompts.build_meta(p["script"], sents, [c[1] for c in chapters(p)])


def set_meta(p, text):
    data = prompts.extract_json(text) if isinstance(text, str) else text
    if not isinstance(data, dict):
        raise ValueError("업로드 정보 JSON 모양이 아니에요. AI의 답 전체를 넣어 주세요.")
    data = dict(data)
    for k in ("titles", "tags", "thumb_texts"):
        data[k] = [str(t).strip() for t in (data.get(k) or []) if not prompts.is_placeholder(t)]
    if not data["titles"] and prompts.is_placeholder(data.get("description")):
        raise ValueError("제목과 설명이 비어 있어요. 지시문이 아니라 AI의 답을 넣어 주세요.")
    data["titles"] = [prompts.with_title_prefix(t) for t in data["titles"]]
    p["meta"] = {"titles": data.get("titles", []), "description": data.get("description", ""), "tags": data.get("tags", []),
                 "thumb_texts": data.get("thumb_texts", []), "pinned_comment": data.get("pinned_comment", ""),
                 "shorts": data.get("shorts") or {},
                 "shorts_comment": prompts.fix_shorts_comment(data.get("shorts_comment"), (data.get("shorts") or {}).get("title", ""))}


def run_meta(p, cfg, ctx):
    ctx.report(message="제목·설명·태그 만드는 중", done=0, total=1)
    set_meta(p, ai.generate_text(cfg, meta_prompt(p), schema=prompts.META_SCHEMA, max_tokens=16000))


def full_description(p):
    m = p.get("meta") or {}
    desc = m.get("description", "")
    ch = chapters(p)
    if len(ch) >= 3:
        desc += "\n\n" + "\n".join(f"{fmt_time(t)} {name}" for t, name in ch)
    return desc


def thumbcopy_prompt(p):
    title = ((p.get("meta") or {}).get("titles") or [""])[0] or p.get("name", "")
    return prompts.build_thumbcopy(p.get("script") or "", title)


def set_thumbcopy(p, text):
    data = prompts.extract_json(text) if isinstance(text, str) else text
    items = data.get("thumbs") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise ValueError("썸네일 문구 JSON 모양이 아니에요. AI의 답 전체를 넣어 주세요.")
    out = []
    for it in items:
        if isinstance(it, str):
            it = {"text": it}
        if not isinstance(it, dict):
            continue
        t = str(it.get("text") or "").replace("\\n", "\n").strip()
        if prompts.is_placeholder(t):
            continue
        out.append({"text": t, "type": str(it.get("type") or "").strip(), "why": str(it.get("why") or "").strip()})
    if not out:
        raise ValueError("문구가 비어 있어요. 지시문이 아니라 AI의 답을 넣어 주세요.")
    p["thumb_hooks"] = out[:12]


def run_thumbcopy(p, cfg, ctx):
    if not (p.get("script") or "").strip():
        raise ValueError("대본이 있어야 썸네일 문구를 만들 수 있어요.")
    ctx.report(message="후킹 썸네일 문구 만드는 중", done=0, total=1)
    set_thumbcopy(p, ai.generate_text(cfg, thumbcopy_prompt(p), schema=prompts.THUMBCOPY_SCHEMA, max_tokens=4000))


def shorts_range(p):
    """쇼츠에 쓸 구간: 사용자가 고른 후보가 먼저, 없으면 업로드 정보의 추천."""
    return p.get("shorts_choice") or (p.get("meta") or {}).get("shorts") or {}


def _shorts_rows(p):
    if p.get("audio"):
        speed = min(max(float((p.get("video") or {}).get("shorts_speed") or 1.0), 1.0), 1.5)
        return [(i, s["text"], (s["end"] - s["start"]) / speed) for i, s in enumerate(p["audio"]["sentences"])]
    return [(i, s["text"], None) for i, s in enumerate(textutil.split_sentences(p.get("script") or ""))]


def shortspick_prompt(p):
    return prompts.build_shortspick(_shorts_rows(p))


def _span_seconds(rows, a, b):
    secs = [r[2] for r in rows[a:b + 1]]
    if any(x is None for x in secs):
        return round(sum(len(r[1].replace(" ", "")) for r in rows[a:b + 1]) / 5.5, 1)
    return round(sum(secs), 1)


def set_shortspick(p, text):
    data = prompts.extract_json(text) if isinstance(text, str) else text
    items = data.get("picks") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise ValueError("쇼츠 구간 JSON 모양이 아니에요. AI의 답 전체를 넣어 주세요.")
    rows = _shorts_rows(p)
    n = len(rows)
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        try:
            a, b = int(it.get("first")), int(it.get("last"))
        except (TypeError, ValueError):
            continue
        a, b = max(0, min(a, n - 1)), max(0, min(b, n - 1))
        if b < a:
            a, b = b, a
        title = strip_label(str(it.get("title") or "").strip())
        out.append({"first": a, "last": b, "title": title, "hook": str(it.get("hook") or "").strip(),
                    "cliff": str(it.get("cliff") or "").strip(), "seconds": _span_seconds(rows, a, b),
                    "comment": prompts.fix_shorts_comment(it.get("comment"), title),
                    "text": " ".join(r[1] for r in rows[a:b + 1])})
    if not out:
        raise ValueError("쇼츠 후보가 비어 있어요. 지시문이 아니라 AI의 답을 넣어 주세요.")
    p["shorts_picks"] = out[:5]
    p["shorts_choice"] = {k: out[0][k] for k in ("first", "last", "title", "comment")}


def run_shortspick(p, cfg, ctx):
    if not (p.get("script") or "").strip():
        raise ValueError("대본이 있어야 쇼츠 구간을 고를 수 있어요.")
    ctx.report(message="쇼츠로 쓸 가장 강한 장면 고르는 중", done=0, total=1)
    set_shortspick(p, ai.generate_text(cfg, shortspick_prompt(p), schema=prompts.SHORTSPICK_SCHEMA, max_tokens=8000))


def run_thumbs(p, cfg, ctx, folder, scene=0, text=None):
    folder = Path(folder)
    scenes = (p.get("storyboard") or {}).get("scenes") or []
    src = None
    if scenes:
        sc = scenes[min(scene, len(scenes) - 1)]
        if sc.get("image") and (folder / sc["image"]).exists():
            src = sc["image"]
    if not src:
        raise ai.AiError("썸네일에 쓸 장면 이미지가 없습니다. 이미지를 먼저 만들어 주세요.")
    text = text or ((p.get("meta") or {}).get("thumb_texts") or [p.get("name", "")])[0]
    font_rel = _ensure_font(p, folder)
    (folder / "out").mkdir(exist_ok=True)
    files = []
    for k, theme in enumerate(render.THUMB_THEMES):
        ctx.check()
        rel = f"out/thumb_{k + 1}.jpg"
        render.thumbnail(folder, src, rel, text, font_rel, theme)
        files.append(rel)
    p["outputs"]["thumbs"] = files


def export_package(p, folder):
    """다른 편집 프로그램(캡컷·프리미어)용 묶음: 장면 그림, 음성, 자막, 장면 시간표."""
    folder = Path(folder)
    out = folder / "out" / "edit_package.zip"
    out.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        if p.get("audio"):
            z.write(folder / p["audio"]["narration"], "narration.wav")
            render.write_srt(folder / "out" / "_pkg.srt", cues_for(p["audio"]["sentences"], p["sub"].get("max_chars", 25)))
            z.write(folder / "out" / "_pkg.srt", "subtitles.srt")
        rows = ["장면,시작,끝,길이,파일,설명"]
        if p.get("storyboard") and p.get("audio"):
            for i, ((s, e), sc) in enumerate(zip(scene_times(p), p["storyboard"]["scenes"])):
                f = sc.get("video") or sc.get("image") or ""
                if f and (folder / f).exists():
                    name = f"scenes/{i + 1:03d}{Path(f).suffix}"
                    z.write(folder / f, name)
                else:
                    name = ""
                rows.append(f'{i + 1},{s:.2f},{e:.2f},{e - s:.2f},{name},"{sc.get("visual", "").replace(chr(34), "")}"')
        z.writestr("scenes.csv", "﻿" + "\n".join(rows))
        z.writestr("script.txt", p.get("script", ""))
    return out
