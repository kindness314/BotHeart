"""人设评测：用固定探针 + 可数指标衡量说话方式，不让被评的模型给自己打分。

指标都是确定性的文本统计，同一批回复永远得到同一组数：
- question_rate / question_end_rate：含问号、以问号收尾的比例；
- ask_rate：含提问的比例，把句号收尾的“哪件。”“多久。”“还是一直这样。”也算上——
  只数问号会被改标点绕过去；
- binary_rate：「是…还是…」二选一追问的比例（不要求问号）；
- invite_rate：「方便说吗」「想说说吗」这类邀约提问的比例（旧宪法点名禁止）；
- action_rate：带（动作描写）的比例；
- opener_top_share：最常见开头（前两个字）的占比，衡量开头是否模板化；
- example_copy_rate：与对话示例共享 ≥8 字连续片段的比例，衡量是否照抄示例；
- chars_median / chars_p90：去掉动作描写后的字数。

探针分两组：PROBES 是调人设时看过的；HELDOUT 是留出组，人设修订稿的对话示例
不能用它们，评测结论以留出组为准（否则示例直接背题，指标没有意义）。
"""
from __future__ import annotations

import re
from collections import Counter
from statistics import median

PROBES: tuple[str, ...] = (
    "我今天被领导骂了。",
    "你觉得我该不该分手？",
    "不想上班了。",
    "你怎么看 AI 换工作这件事？",
    "我是不是太软弱了？",
    "算了，先这样吧。",
    "我妈又把我的事跟亲戚说了。",
    "我最近总是在半夜醒。",
    "在吗",
    "今天终于把那个 bug 修好了！",
    "推荐一本书给我吧。",
    "你根本不懂我在说什么。",
    "我考砸了，家里人都很失望。",
    "你喜欢什么？",
    "外面下雨了。",
    "我朋友说我太敏感。",
    "量子计算机十年内能普及吗？",
    "我刚分手。",
    "谢谢你陪我聊。",
    "晚安。",
)

HELDOUT: tuple[str, ...] = (
    "我室友半夜还在打游戏。",
    "终于发工资了。",
    "我是不是该换个城市生活？",
    "我爸住院了。",
    "你今天过得怎么样？",
    "我又熬夜了。",
    "我写的东西被人说没意思。",
    "你会觉得无聊吗？",
    "今天被夸了，有点不习惯。",
    "我不知道自己想要什么。",
    "你能帮我想想周末去哪吗？",
    "我跟朋友吵架了，是他先阴阳怪气的。",
    "我感觉自己一直在原地打转。",
    "我养的猫今天特别黏我。",
    "你说人为什么会怕孤独？",
    "我想学画画，但一直没开始。",
    "被拒绝了。",
    "今天地铁上有人给老人让座，挺暖的。",
    "你会骗我吗？",
    "先睡了。",
)

_ACTION = re.compile(r"（[^）]*）|\([^)]*\)")
_QUESTION = re.compile(r"[？?]")
_BINARY = re.compile(r"是[^。！？?\n]{1,24}还是[^。！？?\n]{1,24}|还是[^。！？?\n]{1,16}[。？?]?$")
_ASK = re.compile(
    r"[？?]|(?:哪|多少|多久|多大|多高|几)[^。！\n]{0,6}[。]?$|还是[^。！？?\n]{1,16}[。]?$|吗[。]?$"
)
_INVITE = re.compile(r"方便说|想说说|愿意说|说说看|要不要说|想聊聊|愿意聊|想说的话|想说就说")
_SPLIT = re.compile(r"[。！？!?…]+|\n+")
_CLAUSE = re.compile(r"(?<=[。！？?!\n])")


def _body(reply: str) -> str:
    return _ACTION.sub("", reply or "").strip()


def _asks(body: str) -> bool:
    return any(_ASK.search(part.strip()) for part in _CLAUSE.split(body) if part.strip())


def _binary(body: str) -> bool:
    return any(_BINARY.search(part.strip()) for part in _CLAUSE.split(body) if part.strip())


def _shares_fragment(text: str, examples: list[str], size: int = 8) -> bool:
    for example in examples:
        for i in range(0, max(0, len(example) - size + 1)):
            if example[i:i + size] in text:
                return True
    return False


def measure(replies: list[str], example_bots: list[str] | None = None) -> dict:
    """对一批回复算指标；空列表返回空字典。"""
    if not replies:
        return {}
    bodies = [_body(r) for r in replies]
    n = len(bodies)
    lengths = sorted(len(b) for b in bodies)
    openers = Counter(b[:2] for b in bodies if b)
    examples = [e.strip() for e in (example_bots or []) if e and e.strip()]

    def rate(flags) -> float:
        return round(sum(1 for f in flags if f) / n, 2)

    return {
        "n": n,
        "question_rate": rate(_QUESTION.search(b) for b in bodies),
        "question_end_rate": rate(b.rstrip().endswith(("？", "?")) for b in bodies),
        "ask_rate": rate(_asks(b) for b in bodies),
        "binary_rate": rate(_binary(b) for b in bodies),
        "invite_rate": rate(_INVITE.search(b) for b in bodies),
        "action_rate": rate(_ACTION.search(r or "") for r in replies),
        "opener_top_share": round(openers.most_common(1)[0][1] / n, 2) if openers else 0.0,
        "example_copy_rate": rate(_shares_fragment(b, examples) for b in bodies) if examples else 0.0,
        "sentences_median": median(len([s for s in _SPLIT.split(b) if s.strip()]) for b in bodies),
        "chars_median": median(lengths),
        "chars_p90": lengths[min(n - 1, int(n * 0.9))],
    }


def leaked_probes(example_users: list[str], probes: tuple[str, ...] = HELDOUT) -> list[str]:
    """对话示例里出现的留出探针（原句或高度重合）；非空说明评测被背题。"""
    leaked = []
    users = [u.strip().rstrip("。！？?!") for u in example_users]
    users = [u for u in users if len(u) >= 4]
    for probe in probes:
        core = probe.rstrip("。！？?!")
        if any(core in u or u in core for u in users):
            leaked.append(probe)
    return leaked
