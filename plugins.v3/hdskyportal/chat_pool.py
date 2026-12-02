"""话术池：歌词 + 日常短句，日内去重、30 天不复用、同一首歌不连发。

数据文件（与插件同目录，路径用 ``Path(__file__).parent``，不吃当前工作目录）：
- ``lyrics.txt``：``歌名|句子``
- ``phrases.txt``：``句子|标签,标签``

使用记录存 ``kv['pool_used']``（``{sha1(text): "YYYY-MM-DD"}``），上一首存
``kv['pool_last_song']``。
"""
import hashlib
import json
import random
from datetime import datetime, timedelta
from pathlib import Path

__all__ = ["ChatPool", "time_buckets"]

_DATA = Path(__file__).parent
_REUSE_DAYS = 30
_PHRASE_RATIO = 0.5  # 歌词也能掉，50/50 混发


def _load_lyrics() -> list[tuple[str, str]]:
    """读歌词池：每行 ``歌名|句子``。"""
    out = []
    path = _DATA / "lyrics.txt"
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and "|" in line:
            song, text = line.split("|", 1)
            out.append((song.strip(), text.strip()))
    return out


def _load_phrases() -> list[tuple[str, set[str]]]:
    """读短句池：每行 ``句子|标签,标签``。"""
    out = []
    path = _DATA / "phrases.txt"
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        text, _, tags = line.partition("|")
        out.append((text.strip(), {tag.strip() for tag in tags.split(",") if tag.strip()}))
    return out


def time_buckets(now_ms: int) -> set[str]:
    """把本机时间映射成时段标签（与 phrases.txt 的标签对齐）。"""
    from .policy import TZ

    moment = datetime.fromtimestamp(now_ms / 1000, TZ)
    tags: set[str] = set()
    if 6 <= moment.hour < 10:
        tags.add("morning")
    if 11 <= moment.hour < 13:
        tags.add("lunch")
    if 14 <= moment.hour < 16:
        tags.add("afternoon")
    if 17 <= moment.hour < 19:
        tags.add("dinner")
    if moment.hour >= 21:
        tags.add("night")
    weekend = moment.weekday() >= 5 or (moment.weekday() == 4 and moment.hour >= 18)
    tags.add("weekend" if weekend else "weekday")
    return tags


class ChatPool:
    """按「50% 短句 / 50% 歌词」出话术，尽量不重复。"""

    def __init__(self, store, rng: random.Random | None = None):
        """加载资源并记录随机源。"""
        self.store = store
        self.store.init()
        self.rng = rng or random.Random()
        self.lyrics = _load_lyrics()
        self._tagged = _load_phrases()
        self.phrases = [text for text, _ in self._tagged]
        self.last_song: str | None = None
        self.last_kind: str | None = None

    def _used(self) -> dict:
        """读取使用记录。"""
        return json.loads(self.store.kv_get("pool_used") or "{}")

    def _mark(self, text: str) -> None:
        """把一句标记为今天用过。"""
        used = self._used()
        used[hashlib.sha1(text.encode()).hexdigest()] = datetime.now().strftime("%Y-%m-%d")
        self.store.kv_set("pool_used", json.dumps(used))

    def _eligible(self, text: str, used: dict, cutoff: str) -> bool:
        """最近 30 天内没用过才可用。"""
        return used.get(hashlib.sha1(text.encode()).hexdigest(), "") < cutoff

    def _tier(self, text: str, used: dict, cutoff: str, today: str) -> int:
        """候选优先级：0=30 天内没用过，1=今天没用过，2=今天也用过的兜底。"""
        last = used.get(hashlib.sha1(text.encode()).hexdigest(), "")
        if last < cutoff:
            return 0
        if last < today:
            return 1
        return 2

    def next_lyric(self) -> str:
        """取一句歌词；优先避开上一首，30 天池耗尽后逐级放宽，绝不断流。"""
        cutoff = (datetime.now() - timedelta(days=_REUSE_DAYS)).strftime("%Y-%m-%d")
        today = datetime.now().strftime("%Y-%m-%d")
        used = self._used()
        last_song = self.store.kv_get("pool_last_song")
        rows = [(self._tier(text, used, cutoff, today), song, text)
                for song, text in self.lyrics]
        if not rows:
            raise RuntimeError("歌词池为空")
        pool = [row for row in rows if row[1] != last_song] or rows
        best = min(row[0] for row in pool)
        candidates = [row for row in pool if row[0] == best]
        _, song, text = candidates[self.rng.randrange(len(candidates))]
        self._mark(text)
        self.store.kv_set("pool_last_song", song)
        self.last_song = song
        self.last_kind = "lyric"
        return text

    def next_phrase(self, now_ms: int | None = None) -> str:
        """取一句符合当前时段的短句；时段内耗尽时放宽时段，再逐级放宽复用。"""
        cutoff = (datetime.now() - timedelta(days=_REUSE_DAYS)).strftime("%Y-%m-%d")
        today = datetime.now().strftime("%Y-%m-%d")
        used = self._used()
        buckets = time_buckets(now_ms) if now_ms is not None else None

        def collect(match_bucket: bool) -> list[tuple[int, str]]:
            out = []
            for text, tags in self._tagged:
                if match_bucket and buckets is not None and "all" not in tags \
                        and not (tags & buckets):
                    continue
                out.append((self._tier(text, used, cutoff, today), text))
            return out

        rows = collect(True) or collect(False)
        if not rows:
            raise RuntimeError("短句池为空")
        best = min(row[0] for row in rows)
        candidates = [row[1] for row in rows if row[0] == best]
        text = candidates[self.rng.randrange(len(candidates))]
        self._mark(text)
        self.last_kind = "phrase"
        return text

    def next(self, now_ms: int | None = None) -> str:
        """50% 短句 / 50% 歌词；短句不可用时回落歌词。"""
        if self.rng.random() < _PHRASE_RATIO:
            try:
                return self.next_phrase(now_ms)
            except RuntimeError:
                return self.next_lyric()
        return self.next_lyric()
