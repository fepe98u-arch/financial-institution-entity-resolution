"""지역 조합(지역농협·신협·새마을금고 등) 끝말 매칭과 기본 금융기관 목록 파일을 확인한다."""

import pytest

from src.alias_matcher import normalize_for_matching
from src.database.repository import load_default_master
from src.mutual_matcher import decide_mutual, match_mutual


@pytest.mark.parametrize(
    "text, expected_name, expected_label",
    [
        ("강남농협", "강남농협", "지역농협"),
        ("서울강남농업협동조합", "서울강남농협", "지역농협"),
        ("(주)역삼새마을금고", "역삼새마을금고", "새마을금고"),
        ("MG역삼새마을금고", "역삼새마을금고", "새마을금고"),
        ("한마음신용협동조합", "한마음신협", "신협"),
        ("부산시수협", "부산시수협", "지역수협"),
        ("서울신용보증재단", "서울신용보증재단", "신용보증재단"),
        ("강남농협 역삼지점", "강남농협", "지역농협"),
    ],
)
def test_local_union_names_are_recognized(text, expected_name, expected_label):
    match = match_mutual(text)
    assert match is not None
    assert match.canonical_name == expected_name
    assert match.group.label == expected_label


@pytest.mark.parametrize("text", ["농협", "NH농협", "Sh수협", "농협유통", "농협중앙회", "가상상사", "신협중앙회"])
def test_bank_or_central_names_are_not_local_unions(text):
    assert match_mutual(text) is None


def test_ambiguous_union_needs_financial_words_to_confirm():
    group = match_mutual("강남농협").group
    assert decide_mutual(group, "강남농협 | 운영자금 대출이자 지급 | 이자비용 | 장기차입금", False)[0] is True
    assert decide_mutual(group, "강남농협 | 농산물 구매대금 지급 | 원재료 | 외상매입금", False)[0] is False
    assert decide_mutual(group, "강남농협 | 용역비 지급 | 용역비 | 미지급금", False)[0] is False
    # 회사 제출 금융기관 목록(문맥 없음, 금융기관만 적힌 목록)에서는 확정한다.
    assert decide_mutual(group, None, True)[0] is True
    assert decide_mutual(group, None, False)[0] is False


def test_unambiguous_union_confirms_unless_confusing_words():
    group = match_mutual("역삼새마을금고").group
    assert decide_mutual(group, "역삼새마을금고 | 용역비 지급 | 용역비 | 미지급금", False)[0] is True
    assert decide_mutual(group, None, False)[0] is True


def test_default_master_has_no_conflicting_names():
    """기본 목록에서 같은 이름(공백/대소문자 무시)이 서로 다른 기관에 붙어 있으면 안 된다."""
    master = load_default_master()
    owner = {}
    for item in master["institutions"]:
        for text in [item["canonical_name"], *item["aliases"]]:
            key = normalize_for_matching(text)
            assert owner.setdefault(key, item["canonical_name"]) == item["canonical_name"], text
    assert len(master["institutions"]) > 200


def test_default_master_has_no_shared_group_names_as_aliases():
    """'신한','하나','IBK'처럼 그룹 계열사가 함께 쓰는 이름은 별칭이면 안 된다 (문맥 없이 자동 확정됨)."""
    shared = {"신한", "하나", "우리", "국민", "KB", "NH", "IBK", "미래에셋", "삼성", "현대", "롯데", "한화", "KDB", "농협", "수협"}
    master = load_default_master()
    for item in master["institutions"]:
        for alias in item["aliases"]:
            assert normalize_for_matching(alias) not in shared, (item["canonical_name"], alias)
