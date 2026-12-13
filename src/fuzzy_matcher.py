"""유사도(rapidfuzz) 기반 매칭 (FAST PATH 3단계).

오타, 띄어쓰기 차이 등으로 정확 일치/별칭 일치에 실패한 표현을 대상으로
Master/Alias 전체와의 유사도를 계산해 Top-N 후보를 찾는다.
점수는 실제 rapidfuzz 계산값만 사용하며, 임의로 점수를 만들어내지 않는다.
"""

from dataclasses import dataclass

from rapidfuzz import fuzz, process

from src.alias_matcher import InstitutionLookupEntry, normalize_for_matching


@dataclass
class FuzzyCandidate:
    institution_id: int
    canonical_name: str
    matched_text: str
    score: float  # rapidfuzz.fuzz.WRatio 기준 0~100
    full_score: float = 0.0  # rapidfuzz.fuzz.ratio 기준 0~100 (이름 전체가 얼마나 같은지)


def find_fuzzy_candidates(
    vendor_text: str, lookup: dict[str, InstitutionLookupEntry], limit: int = 2
) -> list[FuzzyCandidate]:
    """lookup에 등록된 모든 표준명/별칭과의 유사도 Top-N을 반환한다.

    같은 기관의 표준명/별칭이 여러 개 걸리면 기관마다 가장 높은 것 하나만 남긴다
    (Top2가 Top1과 같은 기관이면 '다른 후보와의 차이'를 잴 수 없기 때문).

    score(WRatio)는 짧은 표현이 긴 이름의 일부이기만 해도 90점이 나온다
    (예: '삼성' vs '삼성생명', 'SK' vs 'SK증권'). 그래서 자동 확정 판단에는
    이름 전체를 비교한 full_score(ratio)를 따로 쓴다.
    """
    if not lookup:
        return []

    normalized_vendor = normalize_for_matching(vendor_text)
    choices = list(lookup.keys())
    matches = process.extract(normalized_vendor, choices, scorer=fuzz.WRatio, limit=max(limit * 5, 10))

    candidates: list[FuzzyCandidate] = []
    seen_institutions = set()
    for matched_key, score, _ in matches:
        entry = lookup[matched_key]
        if entry.institution_id in seen_institutions:
            continue
        seen_institutions.add(entry.institution_id)
        full_score = fuzz.ratio(normalized_vendor, matched_key)
        candidates.append(
            FuzzyCandidate(entry.institution_id, entry.canonical_name, entry.match_text, score, full_score)
        )
        if len(candidates) >= limit:
            break
    return candidates
