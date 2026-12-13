import polars as pl

from src.database.models import InstitutionAlias, InstitutionMaster
from src.normalization_pipeline import apply_normalization, build_persistable_rows, resolve_vendor_expressions

THRESHOLD = 90.0


def _make_institution(
    institution_id: int, canonical_name: str, aliases: list[str], institution_type: str = "BANK"
) -> InstitutionMaster:
    institution = InstitutionMaster(
        institution_id=institution_id, canonical_name=canonical_name, institution_type=institution_type, active=True
    )
    institution.aliases = [
        InstitutionAlias(alias_text=text, alias_type="ALIAS", active=True) for text in aliases
    ]
    return institution


def _institutions():
    return [
        _make_institution(1, "NH농협은행", ["농협은행", "농은", "NH농협"]),
        _make_institution(2, "KB국민은행", ["국민은행", "KB국민"]),
    ]


def test_resolve_exact_alias_and_unresolved():
    texts = ["NH농협은행", "농은", "테스트전자"]
    results = resolve_vendor_expressions(texts, _institutions(), THRESHOLD)

    assert results["NH농협은행"]["normalization_method"] == "EXACT"
    assert results["농은"]["normalization_method"] == "ALIAS"
    assert results["테스트전자"]["normalization_method"] == "UNRESOLVED"
    assert results["테스트전자"]["review_status"] == "NEEDS_REVIEW"


def test_resolve_does_not_confirm_negative_examples():
    """OO농협/농협유통/NH투자는 FAST PATH만으로는 자동 확정되면 안 된다."""
    texts = ["OO농협", "농협유통", "NH투자"]
    results = resolve_vendor_expressions(texts, _institutions(), THRESHOLD)

    for text in texts:
        assert results[text]["review_status"] == "NEEDS_REVIEW", text
    # 'OO농협'은 지역농협 이름 형태로 알아보지만, 구매처일 수도 있어 문맥 없이는 확정하지 않는다.
    assert results["OO농협"]["normalization_method"] == "MUTUAL"
    assert results["OO농협"]["canonical_institution"] == "OO농협"
    for text in ["농협유통", "NH투자"]:
        assert results[text]["normalization_method"] == "UNRESOLVED", text
        assert results[text]["canonical_institution"] is None, text


def test_partial_name_is_not_auto_confirmed_by_fuzzy():
    """'농협'처럼 등록된 이름('NH농협')의 일부일 뿐인 표현은 Fuzzy 90점이어도 자동 확정하지 않는다."""
    results = resolve_vendor_expressions(["농협", "국민"], _institutions(), THRESHOLD)
    for text in ["농협", "국민"]:
        assert results[text]["review_status"] == "NEEDS_REVIEW", text


def test_legal_form_and_branch_are_ignored():
    results = resolve_vendor_expressions(["(주)농협은행", "국민은행 역삼지점", "KB국민 강남"], _institutions(), THRESHOLD)
    assert results["(주)농협은행"]["canonical_institution"] == "NH농협은행"
    assert results["국민은행 역삼지점"]["canonical_institution"] == "KB국민은행"
    assert results["KB국민 강남"]["canonical_institution"] == "KB국민은행"
    for text in results:
        assert results[text]["review_status"] == "AUTO", text


def test_apply_normalization_adds_columns_and_preserves_original():
    df = pl.DataFrame({"거래처": ["NH농협은행", "농은", "테스트전자"], "금액": [1000, 2000, 3000]})
    result, error = apply_normalization(df, "거래처", _institutions(), THRESHOLD, use_embedding=False)

    assert error is None
    assert "거래처" in result.columns
    assert "금액" in result.columns
    assert "canonical_institution" in result.columns
    assert result.height == 3

    row = result.filter(pl.col("거래처") == "NH농협은행").to_dicts()[0]
    assert row["canonical_institution"] == "NH농협은행"
    assert row["normalization_method"] == "EXACT"


def test_apply_normalization_broadcasts_to_repeated_rows():
    df = pl.DataFrame({"거래처": ["농은", "농은", "농은"], "금액": [1, 2, 3]})
    result, _ = apply_normalization(df, "거래처", _institutions(), THRESHOLD, use_embedding=False)

    assert result["canonical_institution"].unique().to_list() == ["NH농협은행"]


def test_build_persistable_rows_uses_voucher_column_as_original_row_id():
    df = pl.DataFrame({"전표번호": ["V001", "V002"], "거래처": ["NH농협은행", "테스트전자"]})
    result, _ = apply_normalization(df, "거래처", _institutions(), THRESHOLD, use_embedding=False)

    institutions_by_id = {i.institution_id: i for i in _institutions()}
    rows = build_persistable_rows(result, institutions_by_id, voucher_column="전표번호")

    assert rows[0]["original_row_id"] == "V001"
    assert rows[0]["institution_type"] == "BANK"
    assert rows[1]["original_row_id"] == "V002"
    assert rows[1]["institution_type"] is None  # UNRESOLVED라 institution_id가 없음


def test_build_persistable_rows_falls_back_to_row_number():
    df = pl.DataFrame({"거래처": ["NH농협은행", "테스트전자"]})
    result, _ = apply_normalization(df, "거래처", _institutions(), THRESHOLD, use_embedding=False)

    rows = build_persistable_rows(result, {})
    assert rows[0]["original_row_id"] == "0"
    assert rows[1]["original_row_id"] == "1"


def test_general_vendors_are_excluded_but_possible_institutions_are_kept():
    """금융기관 근거가 없는 일반 거래처는 제외(EXCLUDED)하고, 근거가 하나라도 있으면 남긴다."""
    df = pl.DataFrame(
        {
            "거래처": ["가상상사", "ABC부품", "농협유통", "가나다캐피탈대부", "홍길동", "강남농협", "농협"],
            "context_text": [
                "가상상사 | 용역비 지급 | 용역비 | 보통예금",
                "ABC부품 | 부품 구매대금 지급 | 원재료 | 외상매입금",
                "농협유통 | 상품 매입대금 지급 | 상품 | 외상매입금",
                "가나다캐피탈대부 | 수수료 지급 | 지급수수료 | 보통예금",
                "홍길동 | 차입금 이자 지급 | 이자비용 | 보통예금",
                "강남농협 | 농산물 구매대금 지급 | 원재료 | 외상매입금",
                "농협 | 용역비 지급 | 용역비 | 보통예금",
            ],
        }
    )
    result, _ = apply_normalization(
        df, "거래처", _institutions(), THRESHOLD, use_embedding=False, context_column="context_text"
    )
    status = dict(zip(result["거래처"].to_list(), result["review_status"].to_list()))

    # 이름·문맥 어디에도 근거가 없음 ('보통예금'의 '예금'만으로는 금융거래로 보지 않음)
    assert status["가상상사"] == "EXCLUDED"
    assert status["ABC부품"] == "EXCLUDED"
    # '농협'이 들어가도 유통회사 + 상품 매입 거래라 금융기관 근거가 없다
    assert status["농협유통"] == "EXCLUDED"
    # 이름에 금융 단어 / 문맥에 이자·차입 / 조합 이름 형태 → 사람이 확인
    assert status["가나다캐피탈대부"] == "NEEDS_REVIEW"
    assert status["홍길동"] == "NEEDS_REVIEW"
    assert status["강남농협"] == "NEEDS_REVIEW"
    # 등록된 이름('NH농협')의 일부라 은행일 수도 있음 → 사람이 확인
    assert status["농협"] == "NEEDS_REVIEW"

    excluded = result.filter(pl.col("review_status") == "EXCLUDED")
    assert excluded["canonical_institution"].null_count() == excluded.height


def test_company_list_is_never_excluded():
    """회사 제출 금융기관 목록은 모두 금융기관이라고 보므로 일반 거래처 제외를 하지 않는다."""
    df = pl.DataFrame({"기관명": ["가상상사"]})
    result, _ = apply_normalization(df, "기관명", _institutions(), THRESHOLD, use_embedding=False, assume_financial=True)
    assert result["review_status"].to_list() == ["NEEDS_REVIEW"]


def _bank_and_capital():
    bank = _make_institution(1, "신한은행", ["신한 BIZ"])
    capital = _make_institution(2, "우리금융캐피탈", ["아주캐피탈"], institution_type="CAPITAL")
    for institution in (bank, capital):
        institution.keywords = "대출,차입,이자"
        institution.negative_keywords = None
    return [bank, capital]


def test_ai_pick_with_different_name_is_replaced_by_letter_similar_candidate():
    """실측 사례: 오타 '신한은헹'에 AI는 우리금융캐피탈(0.948)을 골랐다. 글자로 비슷한 신한은행을 추천해야 한다."""
    from src.fuzzy_matcher import FuzzyCandidate
    from src.normalization_pipeline import _resolve_ai_path_one

    institutions = _bank_and_capital()
    ai_pick = FuzzyCandidate(2, "우리금융캐피탈", "우리금융캐피탈", 0.948)
    fuzzy_top = FuzzyCandidate(1, "신한은행", "신한은행", 75.0)

    row = _resolve_ai_path_one(
        "신한은헹", "신한은헹 | 대출이자 지급 | 이자비용 | 장기차입금", [ai_pick],
        {i.institution_id: i for i in institutions}, 0.85, fuzzy_top,
    )
    assert row["canonical_institution"] == "신한은행"
    assert row["review_status"] == "NEEDS_REVIEW"


def test_ai_cannot_auto_confirm_institution_whose_name_is_different():
    """AI 점수·금융 키워드가 기준을 넘어도, 이름 글자가 전혀 다르면 자동 확정하지 않는다."""
    from src.fuzzy_matcher import FuzzyCandidate
    from src.normalization_pipeline import _resolve_ai_path_one

    institutions = _bank_and_capital()
    ai_pick = FuzzyCandidate(2, "우리금융캐피탈", "우리금융캐피탈", 0.95)

    row = _resolve_ai_path_one(
        "테스트전자", "테스트전자 | 대출이자 지급 | 이자비용 | 장기차입금", [ai_pick],
        {i.institution_id: i for i in institutions}, 0.85, None,
    )
    assert row["review_status"] == "NEEDS_REVIEW"
    assert "이름이 달라" in row["reason"]
