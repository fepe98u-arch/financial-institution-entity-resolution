"""상호금융·지역 조합 이름을 끝말로 알아보는 매칭 (FAST PATH 정확/별칭 일치 다음 단계).

지역농협·신협·새마을금고·지역수협·산림조합·지역 신용보증재단은 전국에 수천 곳이라
금융기관 Master에 하나하나 넣을 수 없다. 대신 '강남농협', '역삼새마을금고'처럼
이름 끝말로 종류를 알아보고, 표준명은 그 조합 이름 자체로 정리한다 — 조회서는
중앙회가 아니라 개별 조합으로 보내야 하므로 조합 이름을 뭉개지 않는다.

지역농협·축협·수협·산림조합은 금융업과 함께 농산물·수산물·자재를 파는 구매처이기도
하다 (계획서의 'OO농협 + 농산물 구매대금' 예시). 그래서 이 종류(ambiguous=True)는
문맥에 금융거래 단어가 있을 때만 자동 확정하고, 나머지는 사람이 확인하게 한다.
새마을금고·신협·신용보증재단은 사실상 금융업만 하므로 혼동 단어가 없으면 확정한다.
"""

import re
from dataclasses import dataclass

from src.alias_matcher import clean_vendor_name

MUTUAL_FINANCIAL_KEYWORDS = ["대출", "차입", "이자", "예금", "적금", "출자", "예탁", "송금", "계좌", "보증"]
MUTUAL_NEGATIVE_KEYWORDS = [
    "농산물", "수산물", "축산물", "원재료", "상품", "매입", "구매", "비료", "사료", "하나로마트", "마트", "판매", "유통", "자재", "묘목",
]


@dataclass(frozen=True)
class MutualGroup:
    label: str  # 화면/설명용 종류 이름
    suffixes: tuple[str, ...]  # 긴 것부터: 정식 명칭 → 줄임말
    standard_suffix: str  # 표준명에 붙일 끝말 (예: '농업협동조합' → '농협')
    ambiguous: bool  # True면 구매처일 수도 있어 문맥 근거가 있어야 자동 확정
    institution_type: str


MUTUAL_GROUPS = [
    MutualGroup("새마을금고", ("새마을금고",), "새마을금고", False, "MUTUAL"),
    MutualGroup("신협", ("신용협동조합", "신협"), "신협", False, "MUTUAL"),
    MutualGroup("신용보증재단", ("신용보증재단",), "신용보증재단", False, "GUARANTEE"),
    MutualGroup("지역축협", ("축산업협동조합", "축협"), "축협", True, "MUTUAL"),
    MutualGroup("지역수협", ("수산업협동조합", "수협"), "수협", True, "MUTUAL"),
    MutualGroup("산림조합", ("산림조합",), "산림조합", True, "MUTUAL"),
    MutualGroup("지역농협", ("농업협동조합", "농협"), "농협", True, "MUTUAL"),
]

# 끝말 앞에 이 말만 있으면 지역 조합이 아니라 은행/중앙회 쪽 이름이다 (예: 'NH농협', 'Sh수협').
_NOT_LOCAL_PREFIXES = {"", "NH", "엔에이치", "SH", "MG", "중앙", "농협", "수협"}


@dataclass
class MutualMatch:
    canonical_name: str
    group: MutualGroup


def match_mutual(vendor_text: str) -> MutualMatch | None:
    """이름 끝말로 지역 조합인지 알아본다. 아니면 None."""
    name = "".join(clean_vendor_name(vendor_text).split())
    name = re.sub(r"^MG", "", name)
    for group in MUTUAL_GROUPS:
        for suffix in group.suffixes:
            if name.endswith(suffix):
                prefix = name[: -len(suffix)]
                if prefix.upper() in _NOT_LOCAL_PREFIXES or prefix.endswith("중앙"):
                    return None
                return MutualMatch(prefix + group.standard_suffix, group)
    return None


def mutual_keyword_hits(context_text: str | None) -> tuple[list[str], list[str]]:
    """문맥에 있는 (금융거래 단어, 혼동 단어)를 돌려준다."""
    context_text = context_text or ""
    positive = [k for k in MUTUAL_FINANCIAL_KEYWORDS if k in context_text]
    negative = [k for k in MUTUAL_NEGATIVE_KEYWORDS if k in context_text]
    return positive, negative


def decide_mutual(group: MutualGroup, context_text: str | None, assume_financial: bool) -> tuple[bool, str]:
    """(자동 확정 여부, 근거)를 돌려준다.

    assume_financial: 회사 제출 금융기관 목록처럼 '금융기관만 적힌 목록'이면 True.
    """
    if context_text is None:
        if assume_financial or not group.ambiguous:
            return True, f"[조합 이름] '{group.label}' 이름 형태 — 금융기관 목록/명확한 이름이라 확정"
        return False, f"[조합 이름] '{group.label}' 이름 형태지만 문맥이 없어 구매처인지 알 수 없음 — 검토 필요"

    positive, negative = mutual_keyword_hits(context_text)
    if negative:
        return False, f"[조합 이름] '{group.label}' 이름 형태지만 문맥에 혼동 방지 키워드 {negative} 포함 → 검토 필요"
    if not group.ambiguous:
        return True, f"[조합 이름] '{group.label}' 이름 형태, 혼동 방지 키워드 없음 → 자동 확정"
    if positive:
        return True, f"[조합 이름] '{group.label}' 이름 형태 + 금융 키워드 {positive} → 자동 확정"
    return False, f"[조합 이름] '{group.label}' 이름 형태지만 금융 키워드가 없어 구매처일 수 있음 — 검토 필요"
