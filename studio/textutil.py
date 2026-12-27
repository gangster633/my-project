"""대본 텍스트 처리: 문장 나누기, 자막 줄 나누기, 숫자를 한국어 읽기로 바꾸기, 대본 자동 점검."""
import re

# ---------------- 문장 나누기 ----------------

_SENT_END = re.compile(r'(?<=[.!?…。！？])["\'”’)\]]*\s+')


def split_sections(script):
    """'## 소제목' 줄을 기준으로 [(제목, 본문)] 목록. 제목 없는 첫 부분은 제목 ''."""
    sections, title, buf = [], "", []
    for line in script.replace("\r\n", "\n").split("\n"):
        m = re.match(r"^\s*#{1,6}\s*(.+?)\s*$", line)
        if m:
            if "".join(buf).strip():
                sections.append((title, "\n".join(buf).strip()))
            title, buf = m.group(1).strip(), []
        else:
            buf.append(line)
    if "".join(buf).strip():
        sections.append((title, "\n".join(buf).strip()))
    return sections


def split_sentences(script):
    """대본을 낭독 단위 문장 목록으로. 각 문장: {text, para_end, section}."""
    out = []
    for title, body in split_sections(script):
        paras = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
        for p in paras:
            p = re.sub(r"\s*\n\s*", " ", p)
            parts = [s.strip() for s in _SENT_END.split(p) if s.strip()]
            merged = []
            for s in parts:  # 아주 짧은 조각("네.")은 다음 문장과 합친다
                if merged and len(merged[-1]) < 6:
                    merged[-1] += " " + s
                else:
                    merged.append(s)
            for s in _split_long(merged):
                clean = strip_pauses(s)
                item = {"text": clean, "para_end": False, "section": title}
                if clean != s:
                    item["say"] = s  # 음성용: 끊어 읽기 표시를 살린 원문
                out.append(item)
            if out:
                out[-1]["para_end"] = True
    return out


def _split_long(sentences, limit=110):
    """너무 긴 문장은 쉼표에서 나눠 음성 합성이 안정적이게 한다."""
    res = []
    for s in sentences:
        while len(s) > limit:
            cut = max(s.rfind(",", 0, limit), s.rfind("，", 0, limit))
            if cut < limit // 3:
                cut = s.rfind(" ", 0, limit)
            if cut < limit // 3:
                break
            res.append(s[:cut + 1].strip())
            s = s[cut + 1:].strip()
        if s:
            res.append(s)
    return res


def plain_text(script):
    """소제목 줄을 뺀 낭독 본문 (끊어 읽기 표시 '/' 는 뺀다)."""
    return "\n\n".join(strip_pauses(body) for _, body in split_sections(script))


def char_count(script):
    return len(re.sub(r"\s", "", plain_text(script)))


# ---------------- 자막 ----------------

def subtitle_chunks(text, max_chars=25, slack=6):
    """문장을 자막 한 화면 단위로 나눈다. 띄어쓰기 경계에서 자른다."""
    words, chunks, cur = text.split(), [], ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > max_chars:
            chunks.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}" if cur else w
    if cur:
        chunks.append(cur)
    # 마지막 조각이 너무 짧으면 앞에 붙인다
    if len(chunks) >= 2 and len(chunks[-1]) <= 4 and len(chunks[-2]) + len(chunks[-1]) + 1 <= max_chars + slack:
        last = chunks.pop()
        chunks[-1] += " " + last
    return chunks or [text]


# ---------------- 숫자 읽기 (자막은 숫자 그대로, 음성만 한국어로) ----------------

_DIG = "영일이삼사오육칠팔구"
_SMALL = ["", "십", "백", "천"]
_BIG = ["", "만", "억", "조", "경"]
_NATIVE = {1: "한", 2: "두", 3: "세", 4: "네", 5: "다섯", 6: "여섯", 7: "일곱", 8: "여덟", 9: "아홉",
           10: "열", 20: "스물", 30: "서른", 40: "마흔", 50: "쉰", 60: "예순", 70: "일흔", 80: "여든", 90: "아흔"}
_NATIVE_COUNTERS = ("시간", "시 ", "명", "개", "살", "마리", "번째", "번 ", "가지", "권", "잔", "대 ", "채", "곳", "달", "벌", "통", "켤레", "그루", "송이", "판")


def sino(n):
    """정수를 한자어 수 읽기로. 12345 -> 만이천삼백사십오"""
    if n == 0:
        return "영"
    if n < 0:
        return "마이너스 " + sino(-n)
    out, group = [], 0
    while n > 0:
        n, chunk = divmod(n, 10000)
        if chunk:
            s = ""
            for i, d in enumerate(reversed(str(chunk).zfill(4))):
                d = int(d)
                if d:
                    s = ("" if d == 1 and i > 0 else _DIG[d]) + _SMALL[i] + s
            if group == 1 and s == "일":  # 일만 -> 만
                s = ""
            out.insert(0, s + _BIG[group])
        group += 1
    return " ".join(out).strip()


def native(n):
    if 1 <= n <= 99:
        tens, ones = divmod(n, 10)
        return (_NATIVE.get(tens * 10, "") if tens else "") + (_NATIVE.get(ones, "") if ones else "")
    return sino(n)


def _decimal(s):
    whole, _, frac = s.partition(".")
    out = sino(int(whole))
    if frac:
        out += " 점 " + "".join(_DIG[int(c)] for c in frac)
    return out


_NUM = re.compile(r"(\d[\d,]*(?:\.\d+)?)(\s?)(%|퍼센트|[가-힣]{0,3}\s?)")


def read_numbers(text):
    """음성용 텍스트: 86주 -> 팔십육 주, 2,500만 원 -> 이천오백만 원, 3명 -> 세 명, 0.4% -> 영 점 사 퍼센트"""
    def rep(m):
        raw, sp, tail = m.group(1), m.group(2), m.group(3)
        num = raw.replace(",", "")
        if "." in num:
            spoken = _decimal(num)
        else:
            try:
                n = int(num)
            except ValueError:
                return m.group(0)
            follow = tail + text[m.end():m.end() + 2]
            native_ok = (0 < n < 100 and any(follow.startswith(c.strip()) for c in _NATIVE_COUNTERS)
                         and not follow.startswith(("시간대", "개월"))          # 3개월 -> 삼 개월
                         and not (follow.startswith("대") and n % 10 == 0))    # 30대 -> 삼십 대 (나이대)
            if native_ok:
                spoken = "스무" if n == 20 else native(n)
            else:
                spoken = sino(n)
        if tail == "%":
            return spoken + " 퍼센트"
        if tail.startswith("월") and num in ("6", "10"):
            spoken = {"6": "유", "10": "시"}[num]
        if num == "1" and tail[:1] in ("만", "천", "백", "십"):  # 1만 -> 만, 1천만 -> 천만
            spoken = ""
        # 큰 단위(만·억·천)와 '여'는 붙이고, 나머지 단위(곳·원·명 등)는 띄워 읽어야 자연스럽다
        if tail and not sp and tail[:1] not in ("만", "억", "조", "천", "백", "십", "여", "월", "일"):
            sp = " "
        return spoken + sp + tail
    # 분수: 1/3 -> 삼분의 일
    text = re.sub(r"(?<![\d/])(\d{1,3})/(\d{1,3})(?![\d/])", lambda m: f"{sino(int(m.group(2)))}분의 {sino(int(m.group(1)))}", text)
    return _NUM.sub(rep, text)


def apply_dictionary(text, rules):
    """발음 사전 'A=B' 규칙 적용 (음성에만)."""
    for line in (rules or "").splitlines():
        if "=" in line:
            a, b = line.split("=", 1)
            if a.strip():
                text = text.replace(a.strip(), b.strip())
    return text


# 대본에서 끊어 읽을 곳 표시: 단어 사이의 '/' (1/3, km/h 처럼 숫자·영문 사이는 제외)
_PAUSE_MARK = re.compile(r"\s*(?<![0-9A-Za-z])/(?![0-9A-Za-z/])\s*")
PAUSE = "\u23f8"  # 음성 합성 직전에 각 음성 엔진의 쉼으로 바뀐다


PAUSE_AUTO = "\u23f5"  # 자동 끊어 읽기 (짧은 쉼)

# 사람이 낭독할 때 쉬는 자리: 문장 첫머리 접속어 뒤, 이음말(~는데·~지만·~면서·~려면) 뒤, 첫머리 주제 부분(~에는·~으로는) 뒤
_DISCOURSE = {"그런데", "그래서", "그러니까", "하지만", "다만", "물론", "반대로", "참고로", "결국", "게다가", "사실", "특히",
              "즉", "첫째", "둘째", "셋째", "그러면", "이번엔", "이번에는", "만약", "혹시", "아니면", "따라서", "정리하면"}
_CONNECT = re.compile(r"(는데|은데|ㄴ데|면서|니까|으니|려면|다면|라면|더라도|거나|도록|자마자|는데요|면요|"
                      r"(?:하|했|았|었|였|겠|이|되|됐|있|없|않|맞|같|싶|좋|많|다|르|지|끓|크|작)지만)$")
_CONNECT_CAUSE = re.compile(r"(해서|아서|어서|여서|라서)$")  # 짧은 '~어서'는 붙여 읽는 게 자연스러워 길 때만
_TOPIC = re.compile(r"(에는|에서는|으로는|로는|부터는|까지는|에게는|한테는|보다는|에서도)$")


def _nchar(s):
    return len(re.sub(r"\s", "", s))


def auto_phrase(text, mark=PAUSE_AUTO):
    """긴 문장에 사람처럼 짧게 쉬는 자리를 넣는다 (한 문장에 최대 2곳)."""
    toks = text.split(" ")
    if _nchar(text) < 20 or len(toks) < 4:
        return text
    cuts = []
    for i in range(len(toks) - 1):
        t = toks[i]
        if re.search(r"[,，/]$", t) or toks[i + 1].startswith(("/", PAUSE, PAUSE_AUTO)) or PAUSE in t:
            continue
        left, right = " ".join(toks[:i + 1]), " ".join(toks[i + 1:])
        w = re.sub(r"[^가-힣0-9]", "", t)
        ok = False
        if i == 0 and w in _DISCOURSE and _nchar(right) >= 10:
            ok = True
        elif i == 1 and toks[0] == "예를" and w == "들어" and _nchar(right) >= 8:
            ok = True
        elif _CONNECT.search(w) and _nchar(left) >= 6 and _nchar(right) >= 8:
            ok = True
        elif _CONNECT_CAUSE.search(w) and _nchar(left) >= 8 and _nchar(right) >= 12:
            ok = True
        elif _TOPIC.search(w) and not cuts and _nchar(left) >= 4 and _nchar(right) >= 10:
            ok = True
        if ok and (not cuts or _nchar(" ".join(toks[cuts[-1] + 1:i + 1])) >= 8):
            cuts.append(i)
        if len(cuts) >= 2:
            break
    for i in reversed(cuts):
        toks[i] = f"{toks[i]} {mark}"
    return " ".join(toks)


def strip_pauses(text):
    """자막·글자 수용: 끊어 읽기 표시 '/' 를 없앤다."""
    return re.sub(r"\s{2,}", " ", _PAUSE_MARK.sub(" ", text)).strip()


# 표준어로 쓴 대본을 사람이 실제로 말하는 된소리로 읽게 한다(음성에만, 자막은 표준어 그대로).
# 사용자 발음 사전보다 먼저 적용되므로, 사전에서 다시 바꿀 수 있다.
TENSE_WORDS = {
    # 가(값): 원가·정가처럼 '값'을 뜻하는 가
    "물가": "물까", "원가": "원까", "정가": "정까", "단가": "단까", "주가": "주까", "출고가": "출고까", "판매가": "판매까",
    "소비자가": "소비자까", "할인가": "할인까", "최고가": "최고까", "최저가": "최저까", "실거래가": "실거래까", "소비자물가": "소비자물까", "생활물가": "생활물까", "수입물가": "수입물까", "공시가": "공시까", "대가": "대까", "그런데": "그런대", "차관급": "차관끕", "장관급": "장관끕", "국장급": "국장끕", "과장급": "과장끕", "부장급": "부장끕", "임원급": "임원끕", "정상급": "정상끕", "최고급": "최고끕",
    "평가": "평까", "호가": "호까",
    # 권
    "여권": "여꿘", "인권": "인꿘", "채권": "채꿘", "주권": "주꿘", "상품권": "상품꿘", "입장권": "입짱꿘", "항공권": "항공꿘",
    "승차권": "승차꿘", "소유권": "소유꿘", "전세권": "전세꿘", "선거권": "선거꿘", "관람권": "관람꿘", "이용권": "이용꿘",
    "쿠폰권": "쿠폰꿘", "분양권": "분양꿘", "수강권": "수강꿘", "우선권": "우선꿘",
    # 증
    "자격증": "자격쯩", "신분증": "신분쯩", "통증": "통쯩", "할증": "할쯩", "유류할증료": "유류할쯩뇨",
    "합병증": "합병쯩", "후유증": "후유쯩", "건망증": "건망쯩", "우울증": "우울쯩", "불면증": "불면쯩", "갈증": "갈쯩",
    "면허증": "면허쯩", "등록증": "등록쯩", "회원증": "회원쯩", "사원증": "사원쯩", "학생증": "학쌩쯩", "자격": "자격",
    # 점
    "장점": "장쩜", "단점": "단쩜", "초점": "초쩜", "문제점": "문제쩜", "차이점": "차이쩜", "공통점": "공통쩜", "평점": "평쩜",
    "만점": "만쩜", "강점": "강쩜", "약점": "약쩜", "허점": "허쩜", "시점": "시쩜", "관점": "관쩜", "출발점": "출발쩜",
    # 법
    "불법": "불뻡", "헌법": "헌뻡", "민법": "민뻡", "세법": "세뻡", "위법": "위뻡", "문법": "문뻡", "편법": "편뻡",
    "형법": "형뻡", "상법": "상뻡", "합법": "합뻡", "적법": "적뻡", "탈법": "탈뻡",
    # 과·건·수
    "효과": "효꽈", "성과": "성꽈", "인기": "인끼", "인과": "인꽈", "조건": "조껀", "사건": "사껀", "요건": "요껀", "물건값": "물건깝",
    "점수": "점쑤", "횟수": "회쑤", "개수": "개쑤", "건수": "건쑤", "인원수": "이눤쑤", "평수": "평쑤",
    # 성 (가능성 등)
    "가능성": "가능썽", "안정성": "안정썽", "중요성": "중요썽", "필요성": "필요썽", "위험성": "위험썽", "수익성": "수익썽",
    "효율성": "효율썽", "편의성": "편의썽", "투명성": "투명썽", "신뢰성": "신뢰썽", "공정성": "공정썽", "확실성": "확씰썽",
    # 밥·집·길·돈 등 사이시옷 소리
    "김밥": "김빱", "국밥": "국빱", "비빔밥": "비빔빱", "볶음밥": "보끔빱", "보리밥": "보리빱", "아침밥": "아침빱",
    "점심밥": "점심빱", "저녁밥": "저녁빱", "콩밥": "콩빱", "빵집": "빵찝", "술집": "술찝", "국숫집": "국쑤찝",
    "등굣길": "등교낄", "눈길": "눈낄", "산길": "산낄", "밤길": "밤낄", "길가": "길까", "강가": "강까", "물가에": "물까에",
    "용돈": "용똔", "잔돈": "잔똔", "목돈": "목똔", "봄비": "봄삐", "등불": "등뿔", "물고기": "물꼬기", "술잔": "술짠",
    "장바구니": "장빠구니", "손바닥": "손빠닥", "발바닥": "발빠닥", "산새": "산쌔", "목살": "목쌀",
    "뱃살": "배쌀", "등심": "등심", "안심": "안심", "문고리": "문꼬리", "보증금": "보증금",
    "등록금": "등녹끔", "계약금": "계약끔", "적금": "적끔", "예금": "예금", "상금": "상금", "현금": "현금",
}
TENSE_WORDS = {k: v for k, v in TENSE_WORDS.items() if k != v}
# 낱말 전체로 쓰일 때만 바꾼다. 앞에 다른 글자가 붙거나(일제강점기의 '강점') 뒤에 조사가 아닌 글자가
# 붙으면(대가족, 인기척) 다른 낱말이므로 그대로 둔다.
_PARTICLE = "은는이가을를에의도로와과만까부처보요예였야인일께며고서"
_TENSE_RE = re.compile(r"(?<![\uac00-\ud7a3])(" + "|".join(sorted((re.escape(k) for k in TENSE_WORDS), key=len, reverse=True))
                       + r")(?=$|[^\uac00-\ud7a3]|[" + _PARTICLE + "])")
# '대가 끊기다'처럼 대(代)를 잇는다는 뜻의 '대가'는 값을 뜻하는 대가(대까)가 아니다
_DAE_GA_GEN = re.compile(r"\s*(끊|이어|잇|이 끊)")
# 받침 ㄹ 뒤 '게요/게' (볼게요, 할게요, 드릴게요) → 께요
_L_GE = re.compile(r"([\uac00-\ud7a3])(게요|게)(?=[\s.,!?]|$)")


# '○○값'(빵값·커피값·카드값)은 모두 '깝'. 낱말 첫머리의 '값'(값이 올라요)은 그대로
_GAP = re.compile(r"(?<=[\uac00-\ud7a3])값")


# '왜'를 Azure 목소리가 '에'로 읽어서 '웨'로 바꾼다(사용자 확인). 낱말로 쓰인 '왜'·'왜냐하면'·'왜요'만, '왜곡' 등은 그대로
_WAE = re.compile(r"(?<![\uac00-\ud7a3])왜(?=[\s.,!?]|$|냐|요)")


def tense_pronounce(text):
    text = _WAE.sub("웨", text)
    def tense(m):
        w = m.group(1)
        if w == "대가" and _DAE_GA_GEN.match(text, m.end()):
            return w
        return TENSE_WORDS[w]
    text = _TENSE_RE.sub(tense, text)
    text = _GAP.sub("깝", text)
    return _L_GE.sub(lambda m: m.group(1) + ("께요" if m.group(2) == "게요" else "께")
                     if (ord(m.group(1)) - 0xAC00) % 28 == 8 else m.group(0), text)


def tts_text(text, dictionary="", numbers=True, auto_pause=False, tense=None):
    text = _PAUSE_MARK.sub(f" {PAUSE} ", text)
    if auto_pause:
        text = auto_phrase(text)
    if numbers if tense is None else tense:  # 한국어 음성일 때만
        text = tense_pronounce(text)
    text = apply_dictionary(text, dictionary)
    if numbers:
        text = read_numbers(text)
    return re.sub(r"[\"“”‘’'\[\]{}<>*#_~`]", "", text)


# ---------------- 대본 자동 점검 ----------------

CLICKBAIT = ["충격", "경악", "소름", "미쳤", "역대급 폭락", "100%", "무조건 오른", "무조건 떨어", "확정", "반드시 오릅", "절대 안 떨어"]
INVEST = ["사세요", "파세요", "매수하세요", "매도하세요", "지금 사야", "지금 팔아야"]


META_NOTE = re.compile(r"대본을 (쓸게요|써 ?드릴게요|작성하겠|쓰겠)|이제 이 내용으로|보강하겠습니다|보강할게요|분량이 (목표|조금)|"
                       r"아래 대본|위 대본|다음 대본|요청하신|참고 자료를 바탕으로|규칙 점검|공백 제외 약|확인했어요\.?$|JSON")


def check_script(script, target_chars=None):
    """규칙 기반 점검. [{level, title, detail}] 목록 (level: ok/warn/bad)."""
    issues = []
    body = plain_text(script)
    n = char_count(script)
    sents = split_sentences(script)
    if target_chars:
        diff = (n - target_chars) / target_chars * 100
        if abs(diff) > 15:
            issues.append({"level": "warn", "title": "분량", "detail": f"목표 {target_chars:,}자 대비 {n:,}자 ({diff:+.0f}%)"})
    long_s = [s["text"] for s in sents if len(s["text"]) > 90]
    if long_s:
        issues.append({"level": "warn", "title": f"긴 문장 {len(long_s)}개", "detail": "듣기 편하도록 짧게 나누면 좋아요. 예: " + long_s[0][:60] + "…"})
    # AI 채팅에서 답을 복사할 때 함께 딸려 온 작업 메모 (예: "이제 이 내용으로 대본을 쓸게요")
    meta = [x["text"] for x in sents if META_NOTE.search(x["text"])]
    if meta:
        issues.append({"level": "bad", "title": "대본이 아닌 문장", "detail": f"AI의 설명 문장이 섞인 것 같아요. 지우고 저장해 주세요: “{meta[0][:50]}”"})
    hook = " ".join(s["text"] for s in sents[:3])
    if re.search(r"안녕하세요|여러분 반갑|오늘은 .{0,12}(알아보|이야기)", hook):
        issues.append({"level": "warn", "title": "도입부", "detail": "첫 3문장에 인사·예고만 있어요. 바로 궁금증을 주는 문장으로 시작하면 이탈이 줄어요."})
    for w in CLICKBAIT:
        if w in body:
            issues.append({"level": "warn", "title": "과장 표현", "detail": f"'{w}' 같은 표현은 신뢰도와 광고 적합성을 떨어뜨릴 수 있어요."})
            break
    for w in INVEST:
        if w in body:
            issues.append({"level": "bad", "title": "투자 권유 표현", "detail": f"'{w}'처럼 매매를 직접 권하는 말은 피하는 게 안전해요."})
            break
    # 같은 문장 시작 반복
    starts = {}
    for s in sents:
        k = s["text"][:6]
        starts[k] = starts.get(k, 0) + 1
    rep = [k for k, v in starts.items() if v >= 6 and len(k) >= 4]
    if rep:
        issues.append({"level": "warn", "title": "반복되는 시작", "detail": f"'{rep[0]}…'로 시작하는 문장이 많아요."})
    banned = [s["text"] for s in sents if re.match(r"(그리고|그래서|그런데)[\s,]", s["text"])]
    if banned:
        issues.append({"level": "warn", "title": "그리고·그래서·그런데", "detail": f"'그리고', '그래서', '그런데'로 시작하는 문장이 {len(banned)}개 있어요: {banned[0][:30]}"})
    secs = [t for t, _ in split_sections(script) if t]
    if n > 3000 and len(secs) < 3:
        issues.append({"level": "warn", "title": "소제목", "detail": "긴 영상은 '## 소제목'을 3개 이상 두면 챕터(타임스탬프)가 자동으로 만들어져요."})
    if not issues:
        issues.append({"level": "ok", "title": "통과", "detail": "규칙 점검을 모두 통과했어요."})
    return issues
