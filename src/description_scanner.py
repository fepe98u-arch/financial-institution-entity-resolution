"""적요(거래 설명)에 적힌 금융기관 이름을 찾는다.

거래처가 일반 회사여도 적요에 '하나은행 계좌로 송금', '강남새마을금고 출자금 납입'처럼
금융기관이 적혀 있으면, 회사가 그 금융기관과 거래(계좌 보유 등)한다는 단서다.
거래처 정규화와는 별개로, 행마다 적요에서 발견한 금융기관 목록(mentioned_institutions)을
붙인다.

오탐을 줄이기 위한 규칙:
- 등록된 표준명/별칭 중 한글 3글자 이상(영문만이면 4글자 이상)만 찾는다. '농은', '산은',
  '신보' 같은 짧은 별칭은 문장 속 다른 말의 일부로 잘못 걸릴 수 있어 제외한다.
- 긴 이름부터 찾는다 ('KB국민은행'이 있으면 그 안의 '국민은행'을 따로 세지 않음).
- '우체국택배'처럼 금융과 무관한 말이 바로 뒤에 붙으면 건너뛴다.
- 지역 조합 이름(…농협, …새마을금고)은 src/mutual_matcher의 규칙을 그대로 쓴다.
"""

import re

import polars as pl

from src.alias_matcher import normalize_for_matching
from src.mutual_matcher import decide_mutual, match_mutual

MENTION_COLUMN = "mentioned_institutions"
MENTION_SEPARATOR = ", "
_NON_FINANCIAL_FOLLOWERS = ("택배", "소포", "등기", "우편")
_TOKEN_SPLIT = re.compile(r"[\s,/·|()\[\]]+")


def _min_length_ok(text: str) -> bool:
    return len(text) >= (4 if text.isascii() else 3)


class DescriptionScanner:
    def __init__(self, institutions):
        name_to_canonical: dict[str, str] = {}
        for institution in institutions:
            if not institution.active:
                continue
            texts = [institution.canonical_name] + [a.alias_text for a in institution.aliases if a.active]
            for text in texts:
                key = normalize_for_matching(text)
                if _min_length_ok(key):
                    name_to_canonical.setdefault(key, institution.canonical_name)
        self._name_to_canonical = name_to_canonical
        keys = sorted(name_to_canonical, key=len, reverse=True)
        self._pattern = re.compile("|".join(re.escape(k) for k in keys)) if keys else None

    def find(self, description: str | None) -> list[str]:
        """적요 하나에서 발견한 금융기관 표준명 목록 (중복 없이, 나온 순서대로)."""
        if not description:
            return []
        found: list[str] = []

        if self._pattern is not None:
            compact = normalize_for_matching(description)
            for match in self._pattern.finditer(compact):
                if compact[match.end():].startswith(_NON_FINANCIAL_FOLLOWERS):
                    continue
                canonical = self._name_to_canonical[match.group(0)]
                if canonical not in found:
                    found.append(canonical)

        for token in _TOKEN_SPLIT.split(description):
            mutual = match_mutual(token) if token else None
            if mutual is None:
                continue
            confirmed, _ = decide_mutual(mutual.group, description, assume_financial=False)
            if confirmed and mutual.canonical_name not in found:
                found.append(mutual.canonical_name)
        return found


def add_description_mentions(df: pl.DataFrame, description_column: str, institutions) -> pl.DataFrame:
    """df에 mentioned_institutions 열(적요에서 발견한 금융기관, ', '로 연결, 없으면 null)을 붙인다.

    같은 적요는 한 번만 검사한다 (고유 적요 수만큼만 반복).
    """
    scanner = DescriptionScanner(institutions)
    unique_descriptions = df.select(pl.col(description_column).cast(pl.Utf8).unique()).to_series().to_list()
    mapping = {}
    for text in unique_descriptions:
        found = scanner.find(text)
        mapping[text] = MENTION_SEPARATOR.join(found) if found else None
    mention_df = pl.DataFrame(
        {"__description": list(mapping), MENTION_COLUMN: list(mapping.values())},
        schema={"__description": pl.Utf8, MENTION_COLUMN: pl.Utf8},
    )
    return (
        df.with_columns(pl.col(description_column).cast(pl.Utf8).alias("__description"))
        .join(mention_df, on="__description", how="left")
        .drop("__description")
    )


def mentions_contain(name: str) -> pl.Expr:
    """mentioned_institutions에 name이 들어 있는 행을 고르는 조건."""
    return pl.col(MENTION_COLUMN).fill_null("").str.split(MENTION_SEPARATOR).list.contains(name)
