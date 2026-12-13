"""'직접 확인' 화면의 쉬운 설명(review_explainer)이 실제 판단 규칙과 맞게 나오는지 확인한다."""

from types import SimpleNamespace

from src.review_explainer import explain_review_item

NH = SimpleNamespace(
    canonical_name="NH농협은행",
    keywords="대출,차입,이자,예금,계좌,송금",
    negative_keywords="농산물,원재료,유통,증권",
)
LABELS = ["거래처", "적요", "계정과목", "상대계정"]


def test_unrelated_vendor_explains_nearest_pick_and_missing_financial_words():
    """'가상상사'처럼 관계없는 이름: 가장 가까운 기관을 고른 것뿐이고 금융거래 단어가 없다고 설명한다."""
    row = {
        "detected_expression": "가상상사",
        "canonical_institution": "NH농협은행",
        "normalization_method": "CONTEXT_RERANK",
        "top1_score": 0.787,
        "top2_candidate": "신한은행",
        "top2_score": 0.714,
        "context_text": "가상상사 | 용역비 지급 | 용역비 | 외상매입금",
    }
    exp = explain_review_item(row, NH, embedding_floor=0.85, institution_count=3, field_labels=LABELS)

    text = " ".join(exp.why_candidate)
    assert "등록된 이름·별칭 어디에도 없습니다" in text
    assert "3개" in text and "항상 하나를" in text
    assert "기준(85%)보다 낮습니다" in text
    assert any("금융거래를 뜻하는 단어" in t for t in exp.why_not_auto)
    assert "금융기관이 아닐 가능성" in exp.hint


def test_negative_keyword_points_to_the_column_it_appears_in():
    """혼동 방지 키워드는 어느 항목(계정과목 등)에 있는지까지 짚어준다."""
    row = {
        "detected_expression": "ABC부품",
        "canonical_institution": "NH농협은행",
        "normalization_method": "CONTEXT_RERANK",
        "top1_score": 0.509,
        "top2_candidate": "신한은행",
        "top2_score": 0.430,
        "context_text": "ABC부품 | 부품 구매대금 지급 | 원재료 | 외상매입금",
    }
    exp = explain_review_item(row, NH, embedding_floor=0.85, institution_count=3, field_labels=LABELS)

    assert any("계정과목('원재료')" in t and "'원재료'" in t for t in exp.why_not_auto)
    assert "일반 거래처일 가능성" in exp.hint


def test_close_top2_score_is_explained():
    row = {
        "detected_expression": "테스트전자",
        "canonical_institution": "NH농협은행",
        "normalization_method": "CONTEXT_RERANK",
        "top1_score": 0.861,
        "top2_candidate": "신한은행",
        "top2_score": 0.840,
        "context_text": "테스트전자 | 물품대 지급 | 상품 | 보통예금",
    }
    exp = explain_review_item(row, NH, embedding_floor=0.85, institution_count=3, field_labels=LABELS)

    assert any("2순위 후보 '신한은행'" in t for t in exp.why_not_auto)
    # '보통예금'의 '예금'은 금융 단어로 잡히지만 그것만으로는 확정하지 않았다고 설명해야 한다.
    assert any("'예금'" in t for t in exp.why_not_auto)


def test_no_context_says_judged_by_name_only():
    row = {
        "detected_expression": "농협",
        "canonical_institution": "NH농협은행",
        "normalization_method": "EMBEDDING",
        "top1_score": 0.909,
        "top2_candidate": None,
        "top2_score": None,
        "context_text": None,
    }
    exp = explain_review_item(row, NH, embedding_floor=0.85, institution_count=3)

    assert any("이름만으로 판단" in t for t in exp.why_not_auto)
