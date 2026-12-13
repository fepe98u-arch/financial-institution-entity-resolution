"""적요에서 금융기관 이름을 찾는 기능(description_scanner)을 확인한다."""

import polars as pl

from src.completeness_checker import compare_completeness, get_institution_detail_rows, summarize_journal_by_institution
from src.database.models import InstitutionAlias, InstitutionMaster
from src.description_scanner import DescriptionScanner, add_description_mentions


def _make(institution_id, name, aliases):
    institution = InstitutionMaster(institution_id=institution_id, canonical_name=name, institution_type="BANK", active=True)
    institution.aliases = [InstitutionAlias(alias_text=a, alias_type="ALIAS", active=True) for a in aliases]
    return institution


INSTITUTIONS = [
    _make(1, "하나은행", ["KEB하나은행", "외환은행"]),
    _make(2, "KB국민은행", ["국민은행", "KB국민"]),
    _make(3, "NH농협은행", ["농협은행", "농은"]),
    _make(4, "우체국", ["우체국예금"]),
]


def test_finds_bank_written_in_description():
    scanner = DescriptionScanner(INSTITUTIONS)
    assert scanner.find("하나은행 송금") == ["하나은행"]
    assert scanner.find("KEB 하나은행 계좌로 대금 송금") == ["하나은행"]  # 띄어쓰기 무시, 같은 기관 한 번만
    assert scanner.find("국민은행→하나은행 자금 이체") == ["KB국민은행", "하나은행"]


def test_longest_name_wins():
    """'KB국민은행' 안의 '국민은행'을 따로 세지 않는다."""
    assert DescriptionScanner(INSTITUTIONS).find("KB국민은행 대출이자") == ["KB국민은행"]


def test_short_aliases_and_non_financial_followers_are_ignored():
    scanner = DescriptionScanner(INSTITUTIONS)
    assert scanner.find("농은 대출이자") == []  # 2글자 별칭은 문장 속에서 찾지 않음
    assert scanner.find("우체국택배 발송비") == []
    assert scanner.find("우체국 예금 이자") == ["우체국"]
    assert scanner.find("사무용품 구입") == []


def test_local_union_in_description():
    scanner = DescriptionScanner(INSTITUTIONS)
    assert scanner.find("강남새마을금고 출자금 납입") == ["강남새마을금고"]
    assert scanner.find("강남농협 운영자금 대출이자") == ["강남농협"]
    # 지역농협은 구매처이기도 해서, 물건 구매 적요에서는 금융기관으로 보지 않음
    assert scanner.find("강남농협 농산물 구매") == []


def _journal():
    df = pl.DataFrame(
        {
            "거래처": ["대한물산", "KB국민은행", "대한물산"],
            "적요": ["하나은행 계좌로 대금 송금", "대출이자 지급", "용역비 지급"],
            "금액": [100, 200, 300],
            "canonical_institution": [None, "KB국민은행", None],
            "review_status": ["EXCLUDED", "AUTO", "EXCLUDED"],
        }
    )
    return add_description_mentions(df, "적요", INSTITUTIONS)


def test_add_description_mentions_keeps_row_order():
    journal = _journal()
    assert journal["mentioned_institutions"].to_list() == ["하나은행", None, None]
    assert journal["금액"].to_list() == [100, 200, 300]


def test_institution_only_in_description_counts_in_completeness():
    """거래처가 일반 회사여도 적요에 나온 하나은행은 분개장에서 발견된 금융기관(B)에 들어간다."""
    journal = _journal()
    company = pl.DataFrame({"기관": ["KB국민은행"], "canonical_institution": ["KB국민은행"], "review_status": ["AUTO"]})

    result = compare_completeness(company, journal, "기관")
    assert result["additional_candidates"] == ["하나은행"]

    summary = summarize_journal_by_institution(journal, ["하나은행"], "금액").to_dicts()[0]
    assert summary["journal_count"] == 1
    assert summary["description_only_count"] == 1
    assert summary["total_amount"] == 100

    detail = get_institution_detail_rows(journal, "하나은행", ["거래처", "적요"])
    assert detail["적요"].to_list() == ["하나은행 계좌로 대금 송금"]
