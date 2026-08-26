"""zip 文件名编码探测（纯标准库）。

zip 规范只在「通用位标记」的第 11 位（``0x800``）置位时保证文件名是 UTF-8；
Windows 自带的「发送到 → 压缩文件夹」、WinRAR 旧版、国产工具生成的包大多不置位，
文件名是本地代码页的原始字节。Python 的 :mod:`zipfile` 对这类名字统一按 cp437
解码，于是中文名在列表里就成了 ``À¨¹¤×÷`` 这样的乱码。

处理链路：

1. 用 ``name.encode('cp437')`` 把 :mod:`zipfile` 解出来的假名字还原成**原始字节**
   （cp437 是 256 个码位的满射，往返无损）；
2. 把整个包所有条目名的原始字节拼起来**整体**试解码——单条目太短，
   "abc" 在任何编码下都成立，只有整体判定才有区分度；
3. 在能无异常解码的候选里挑得分最高的（见 :func:`score_text`）。

不引入 chardet：系统里的 chardet 属发行版包，既不可依赖也违反零依赖原则。
"""

from __future__ import annotations

import zipfile
from typing import Dict, Iterable, List, NamedTuple, Optional, Tuple

#: 候选编码，顺序即同分时的优先级（NAS 场景以简体中文为主）
CANDIDATES: Tuple[str, ...] = ("utf-8", "gbk", "big5", "shift_jis", "cp866", "euc-kr", "cp1252")

#: zip 通用位标记里的「文件名为 UTF-8」标志位
UTF8_FLAG = 0x800

#: :mod:`zipfile` 对非 UTF-8 文件名使用的解码方式
ZIPFILE_FALLBACK = "cp437"

#: 探测时最多取样多少条目名，超大包没必要全量拼接
MAX_SAMPLE_ENTRIES = 2000


class Detection(NamedTuple):
    """探测结果。"""

    #: 最终采用的编码
    encoding: str
    #: 置信度 0~1，用于前端决定是否主动提示「文件名可能不对，试试切换编码」
    confidence: float
    #: 所有候选的得分，供 UI 的编码切换菜单排序
    scores: Dict[str, float]
    #: 是否来自 zip 的 UTF-8 标志位（确定性结论，无需猜测）
    from_flag: bool


def raw_name_bytes(info: zipfile.ZipInfo) -> bytes:
    """取回条目名的原始字节。

    置了 UTF-8 标志位的条目本来就是 UTF-8，按 UTF-8 编回去；
    其余条目是 :mod:`zipfile` 用 cp437 解出来的，按 cp437 编回去。
    """
    if info.flag_bits & UTF8_FLAG:
        return info.filename.encode("utf-8", "surrogateescape")
    try:
        return info.filename.encode(ZIPFILE_FALLBACK)
    except UnicodeEncodeError:
        # 理论上不会发生（cp437 是满射），但代理对等边界情况兜底
        return info.filename.encode("utf-8", "surrogateescape")


#: 字符的「书写体系」分类，用于判断解码结果是否连贯
_SEPARATOR = "sep"


def _script_of(ch: str) -> str:
    """把字符归入书写体系类别；分隔符与数字归为 ``sep``（不参与连贯性判定）。"""
    code = ord(ch)
    if ch.isdigit() or ch in "/\\.-_ ()[]{}#@+,'&!~%$=":
        return _SEPARATOR
    if code < 0x80:
        return "latin" if ch.isalpha() else _SEPARATOR
    if 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF:
        return "cjk"
    if 0x3040 <= code <= 0x30FF:
        return "kana"
    if 0xAC00 <= code <= 0xD7AF:
        return "hangul"
    if 0x0400 <= code <= 0x04FF:
        return "cyrillic"
    if 0x3000 <= code <= 0x303F or 0xFF00 <= code <= 0xFFEF:
        return _SEPARATOR
    if 0x00A0 <= code <= 0x024F:
        return "latin_ext"
    return "other"


#: 各候选编码里「常用字区」的首字节范围。
#:
#: 这是本探测器区分「解对了」和「解出一堆生僻字」的关键信号：各东亚字符集都把
#: 最常用的那几千个字排在一段连续的区里（GB2312 一级字库 0xB0–0xD7、Big5 常用字
#: 0xA4–0xC6、JIS 第一水准 0x88–0x9F、KS X 1001 常用音节 0xB0–0xC8）。用错编码
#: 解出来的字节几乎必然落在这些区之外——``僪僉儏儊儞僩`` 就是 Shift_JIS 的假名
#: 被 GBK 解成二级生僻字的典型样子。
_COMMON_LEAD_RANGES = {
    "gbk": ((0xB0, 0xD7),),
    "gb2312": ((0xB0, 0xD7),),
    "gb18030": ((0xB0, 0xD7),),
    "big5": ((0xA4, 0xC6),),
    "shift_jis": ((0x88, 0x9F),),
    "euc-kr": ((0xB0, 0xC8),),
    "euc_kr": ((0xB0, 0xC8),),
}

#: 需要做常用字判定的字符区间（表意文字；假名/谚文本身就说明解对了）
_IDEOGRAPH_RANGES = ((0x4E00, 0x9FFF), (0x3400, 0x4DBF), (0xF900, 0xFAFF))


def _is_ideograph(code: int) -> bool:
    return any(low <= code <= high for low, high in _IDEOGRAPH_RANGES)


def _ideograph_weight(ch: str, encoding: Optional[str]) -> float:
    """表意文字的权重：常用字给满分，生僻字大幅折价。"""
    ranges = _COMMON_LEAD_RANGES.get((encoding or "").lower().replace("_", "-"))
    if ranges is None:
        ranges = _COMMON_LEAD_RANGES.get((encoding or "").lower())
    if ranges is None:
        return 1.0  # UTF-8 等无法用首字节判定，不做折价
    try:
        encoded = ch.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return 0.15
    if len(encoded) < 2:
        return 1.0
    lead = encoded[0]
    if any(low <= lead <= high for low, high in ranges):
        return 1.0
    return 0.15


def char_score(text: str, encoding: Optional[str] = None) -> float:
    """按字符类别加权：越像「人写的文件名」分越高，范围 0~1。"""
    if not text:
        return 0.0

    good = 0.0
    bad = 0.0
    for ch in text:
        code = ord(ch)
        if ch in "/\\.-_ ()[]{}#@+,'&!~%$=" or ch.isdigit():
            good += 1.0
        elif code < 0x80:
            if ch.isalpha():
                good += 1.0
            elif code < 0x20:
                bad += 3.0          # 控制字符不会出现在正常文件名里
            else:
                good += 0.5
        elif _is_ideograph(code):
            weight = _ideograph_weight(ch, encoding)
            good += weight
            bad += 1.0 - weight
        elif 0x3040 <= code <= 0x30FF:
            good += 1.0             # 平假名 / 片假名
        elif 0xAC00 <= code <= 0xD7AF:
            good += 1.0             # 谚文音节
        elif 0x0400 <= code <= 0x04FF:
            good += 1.0             # 西里尔字母
        elif 0x3000 <= code <= 0x303F or 0xFF00 <= code <= 0xFFEF:
            good += 0.8             # CJK 标点与全角字符
        elif 0xE000 <= code <= 0xF8FF:
            bad += 3.0              # 私用区，几乎等同于「解错了」
        elif ch == "\ufffd":
            bad += 5.0              # 替换字符
        elif 0x00A0 <= code <= 0x024F:
            bad += 1.0              # 拉丁扩展：cp437/cp1252 误判的典型产物
        else:
            bad += 0.5

    total = good + bad
    return good / total if total else 0.0


def coherence(text: str) -> float:
    """书写体系的连贯度，范围 0~1。

    真实文件名里的文字是**成段**的（``ドキュメント``、``工作文档``）；解错编码得到的
    往往是「一个西里尔字母配一个拉丁字母」这样逐字符跳变的串。只看字符类别权重
    分不出这两者——``ГhГLГЕ`` 里每个字符单看都是合法字母——所以再看一层跳变率。
    """
    scripts = [s for s in (_script_of(ch) for ch in text) if s != _SEPARATOR]
    if len(scripts) < 2:
        return 1.0
    transitions = sum(1 for a, b in zip(scripts, scripts[1:]) if a != b)
    return 1.0 - transitions / (len(scripts) - 1)


def score_text(text: str, encoding: Optional[str] = None) -> float:
    """综合得分：字符类别权重 × 书写体系连贯度。"""
    base = char_score(text, encoding)
    if base <= 0.0:
        return 0.0
    # 连贯度不做一票否决：中英混排的文件名（``项目 v2 final.doc``）本就有跳变，
    # 保留 0.35 的基础系数避免误杀。
    return base * (0.35 + 0.65 * coherence(text))


def detect_from_samples(samples: Iterable[bytes], has_utf8_flag: bool = False) -> Detection:
    """对一组原始文件名字节做整体编码探测。"""
    if has_utf8_flag:
        return Detection("utf-8", 1.0, {"utf-8": 1.0}, True)

    blob = b"\n".join(samples)
    if not blob:
        return Detection("utf-8", 1.0, {"utf-8": 1.0}, False)

    # 纯 ASCII 时任何候选结果都一样，直接判 UTF-8，避免无谓的「疑似乱码」提示
    if not any(byte & 0x80 for byte in blob):
        return Detection("utf-8", 1.0, {"utf-8": 1.0}, False)

    scores: Dict[str, float] = {}
    for candidate in CANDIDATES:
        try:
            text = blob.decode(candidate)
        except (UnicodeDecodeError, LookupError):
            continue
        scores[candidate] = round(score_text(text, candidate), 4)

    if not scores:
        # 全部候选都解不动：按 GBK 容错解码，保证界面能显示而不是报错
        return Detection("gbk", 0.0, {}, False)

    priority = {name: index for index, name in enumerate(CANDIDATES)}
    best = max(scores.items(), key=lambda item: (item[1], -priority[item[0]]))
    best_encoding, best_score = best

    ranked = sorted(scores.values(), reverse=True)
    runner_up = ranked[1] if len(ranked) > 1 else 0.0
    # 置信度同时反映「绝对像不像文件名」和「与第二名拉开多少」
    confidence = round(min(1.0, best_score * (0.7 + 0.3 * (best_score - runner_up + 1) / 2)), 4)

    return Detection(best_encoding, confidence, scores, False)


def detect_zip(zip_file: zipfile.ZipFile) -> Detection:
    """对一个已打开的 zip 做文件名编码探测。"""
    infos = zip_file.infolist()
    if not infos:
        return Detection("utf-8", 1.0, {"utf-8": 1.0}, False)

    non_utf8 = [info for info in infos if not (info.flag_bits & UTF8_FLAG)]
    if not non_utf8:
        return Detection("utf-8", 1.0, {"utf-8": 1.0}, True)

    samples = [raw_name_bytes(info) for info in non_utf8[:MAX_SAMPLE_ENTRIES]]
    return detect_from_samples(samples)


def decode_name(info: zipfile.ZipInfo, encoding: Optional[str]) -> str:
    """按给定编码把条目名解出来。

    置了 UTF-8 标志位的条目**永远**按 UTF-8 解，不受用户切换编码影响——
    那是规范保证的确定信息，覆盖它只会制造新的乱码。
    """
    if info.flag_bits & UTF8_FLAG or not encoding:
        return info.filename
    raw = raw_name_bytes(info)
    try:
        return raw.decode(encoding)
    except (UnicodeDecodeError, LookupError):
        return raw.decode(encoding or "gbk", "replace")


def encode_name(name: str, encoding: Optional[str]) -> bytes:
    """把界面上显示的名字编回原始字节，用于按名字定位条目。"""
    if not encoding:
        return name.encode("utf-8", "surrogateescape")
    try:
        return name.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return name.encode("utf-8", "surrogateescape")


def candidate_list() -> List[str]:
    """供前端「切换编码」下拉框使用的候选列表。"""
    return list(CANDIDATES)


#: 文本内容探测的候选编码（比文件名多了 GB18030 与 UTF-16）
TEXT_CANDIDATES: Tuple[str, ...] = (
    "utf-8", "gb18030", "big5", "shift_jis", "euc-kr", "cp1252", "latin-1",
)


def detect_text(data: bytes) -> Tuple[str, str]:
    """探测一段文本的编码并解码，返回 ``(文本, 编码名)``。

    与文件名探测共用打分函数，但候选集更宽：正文里出现生僻字是正常的，
    所以这里更看重「能否无异常解码」与替换字符的比例。
    """
    if not data:
        return "", "utf-8"

    # BOM 是确定性信息，优先于任何猜测
    for bom, name in (
        (b"\xef\xbb\xbf", "utf-8-sig"),
        (b"\xff\xfe\x00\x00", "utf-32-le"),
        (b"\x00\x00\xfe\xff", "utf-32-be"),
        (b"\xff\xfe", "utf-16-le"),
        (b"\xfe\xff", "utf-16-be"),
    ):
        if data.startswith(bom):
            try:
                return data.decode(name), name
            except UnicodeDecodeError:
                break

    best_text = None
    best_name = "utf-8"
    best_score = -1.0
    for candidate in TEXT_CANDIDATES:
        try:
            text = data.decode(candidate)
        except (UnicodeDecodeError, LookupError):
            continue
        score = score_text(text[:4000], candidate)
        if candidate == "utf-8":
            # UTF-8 能解通就几乎一定是 UTF-8：它的多字节序列约束极强，
            # 其他编码的字节流碰巧构成合法 UTF-8 的概率很低。
            score += 0.25
        if score > best_score:
            best_score, best_text, best_name = score, text, candidate

    if best_text is None:
        return data.decode("utf-8", "replace"), "utf-8"
    return best_text, best_name


def looks_binary(data: bytes) -> bool:
    """粗判是否为二进制内容：含 NUL，或不可打印字节占比过高。"""
    if not data:
        return False
    if b"\x00" in data[:8192]:
        return True
    sample = data[:8192]
    printable = sum(
        1 for byte in sample if byte in (9, 10, 13) or 32 <= byte < 127 or byte >= 0x80
    )
    return printable / len(sample) < 0.85
