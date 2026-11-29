#!/usr/bin/env python3
"""PDF 신규 등록 자료를 검증하고 분양가 지표를 독립적으로 재계산한다."""

import argparse
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
import json
from pathlib import Path
import re
import sys
import unicodedata

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
PYEONG = Decimal("3.3058")


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"JSON 키 중복: {key}")
        result[key] = value
    return result


def reject_constant(value):
    raise ValueError(f"JSON 숫자 오류: {value}")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys,
                      parse_constant=reject_constant, parse_float=Decimal)


def decimal(value):
    return Decimal(str(value))


def rounded(value, places=0):
    return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def normalized(value):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", str(value or "")).casefold())


def duplicate_reasons(site, other):
    loc = site["location"]
    other_loc = other.get("location") or {}
    other_address = other_loc.get("address") or other.get("address")
    a = normalized(loc["address"])
    b = normalized(other_address)
    other_date = other.get("noticeDate") or (other.get("schedule") or {}).get("noticeDate")
    identity = normalized(site["name"]) == normalized(other.get("name"))
    same_address = bool(a and a == b)
    same_approval = bool(normalized(site["approvalNo"])
                         and normalized(site["approvalNo"]) == normalized(other.get("approvalNo")))
    pdf_hash = (other.get("registration") or {}).get("pdfSha256")
    if site["id"] == other.get("id"):
        yield "ID"
    if pdf_hash == site["registration"]["pdfSha256"]:
        yield "PDF SHA-256"
    if identity and (not other_date or not site["noticeDate"] or site["noticeDate"] == other_date):
        yield "단지명/공고일"
    if identity and same_address:
        yield "단지명/주소"
    if same_approval and (identity or same_address):
        yield "승인번호/단지명 또는 주소"


def check_duplicates(site, path, root):
    for directory in (root / "data/sites", root / "incoming"):
        for existing in sorted(directory.glob("*.json")):
            if existing.resolve() == path.resolve():
                continue
            try:
                other = read(existing)
            except (OSError, ValueError) as exc:
                yield f"{existing.name}: 중복 비교 실패 ({exc})"
                continue
            if not isinstance(other, dict):
                yield f"{existing.name}: 중복 비교 대상이 JSON 객체가 아님"
                continue
            reasons = list(duplicate_reasons(site, other))
            if existing.parent == root / "data/sites" and existing.stem == site["id"]:
                reasons.append("상세 파일명")
            if reasons:
                yield f"{existing.relative_to(root)}와 중복 후보 ({', '.join(dict.fromkeys(reasons))})"

    index = read(root / "data/index.json")
    for entry in index["sites"]:
        if (root / "data/sites" / f"{entry['id']}.json").is_file():
            continue
        reasons = list(duplicate_reasons(site, entry))
        if reasons:
            yield f"data/index.json의 {entry['id']}와 중복 후보 ({', '.join(reasons)})"


def calculations(site, errors):
    audit = site["registration"]
    floors = defaultdict(list)
    seen = set()
    for row in audit["floorPrices"]:
        key = tuple(normalized(row[k]) for k in ("type", "group", "floor"))
        if key in seen:
            errors.append(f"층별 가격 행 중복: {row['type']} / {row['group']} / {row['floor']}")
        seen.add(key)
        floors[row["type"]].append(row)

    def verify(actual, expected, label):
        if actual != expected:
            errors.append(f"{label}: 입력 {actual}, 재계산 {expected}")

    rows = site["unitMix"]
    types = [row["type"] for row in rows]
    if len(set(map(normalized, types))) != len(types):
        errors.append("타입명 중복")
    if set(floors).difference(types):
        errors.append("타입표에 없는 층별 가격 행")
    units = sum(row["units"] for row in rows)
    building = site["building"]
    if building["totalUnits"] is not None and units > building["totalUnits"]:
        errors.append("타입 세대수 합계가 단지 총세대수를 초과")
    special, general = building.get("specialUnits"), building.get("generalUnits")
    if special is not None and general is not None and rows:
        verify(units, special + general, "공고 공급세대수(특별+일반)")
    total_price = 0
    complete_prices = bool(rows)
    for row in rows:
        t, n = row["type"], row["units"]
        if row["supply"] is not None and row["exclusive"] is not None and row["supply"] < row["exclusive"]:
            errors.append(f"{t}: 공급면적이 전용면적보다 작음")
        if row.get("special") is not None and row.get("general") is not None:
            verify(n, row["special"] + row["general"], f"{t} 공급세대수")
        bands = floors[t]
        known = sum(band["units"] for band in bands if band["units"] is not None)
        if known > n or (bands and all(band["units"] is not None for band in bands) and known != n):
            errors.append(f"{t}: 층별 세대수 합 {known}과 타입 세대수 {n} 불일치")
        priced = bool(bands) and known == n and all(
            band["units"] is not None and band["priceWon"] is not None for band in bands)
        if priced:
            revenue = sum(band["units"] * band["priceWon"] for band in bands)
            total_price += revenue
            average = rounded(decimal(revenue) / n / 10_000, 6)
            pp = rounded(decimal(revenue) * PYEONG / (row["supply"] * n * 10_000)) if row["supply"] else None
            eok = rounded(decimal(revenue) / 100_000_000, 8)
        else:
            complete_prices = False
            average = pp = eok = None
        verify(row["avgPrice"], average, f"{t}.avgPrice")
        verify(row["pyeongPrice"], pp, f"{t}.pyeongPrice")
        verify(row["revenueEok"], eok, f"{t}.revenueEok")

    total_area = sum(row["supply"] * row["units"] for row in rows) if all(row["supply"] for row in rows) else 0
    eligible = sum(row["units"] for row in rows if row["exclusive"] is not None and row["exclusive"] <= 85)
    pricing = site["pricing"]
    verify(pricing["totalRevenueEok"], rounded(decimal(total_price) / 100_000_000, 8) if complete_prices else None,
           "pricing.totalRevenueEok")
    verify(pricing["avgPyeongPrice"], rounded(decimal(total_price) * PYEONG / (total_area * 10_000))
           if complete_prices and total_area else None, "pricing.avgPyeongPrice")
    verify(pricing["kookmin84Ratio"], rounded(decimal(eligible) * 100 / units, 1)
           if units and all(row["exclusive"] is not None for row in rows) else None, "pricing.kookmin84Ratio")
    return set(types)


def verify_terms(site, types, errors):
    dp, loan = site["downPayment"], site["loan"]
    ratios = dp["ratio"], loan["ratio"], site["remainder"]["ratio"]
    known = sum(value for value in ratios if value is not None)
    if known > 100 or (None not in ratios and known != 100):
        errors.append("계약금·중도금·잔금 비율 합계 오류")
    financed = loan.get("financedRatio")
    if financed is not None and (loan["ratio"] is None or financed > loan["ratio"]):
        errors.append("중도금 대출 한도는 중도금 납부 비율 이하여야 함")
    if dp["ratio"] is not None and not dp["structure"]:
        errors.append("계약금 비율의 납부구조 필요")
    steps = dp["steps"] or []
    parts = [step["ratio"] for step in steps if step["ratio"] is not None]
    if dp["ratio"] is not None and (sum(parts) > dp["ratio"] or
                                   (steps and len(parts) == len(steps) and sum(parts) != dp["ratio"])):
        errors.append("계약금 차수별 비율 불일치")
    if loan.get("schedule") is not None and loan.get("count") is not None:
        if len(loan["schedule"]) != loan["count"]:
            errors.append("중도금 납부 횟수와 일정 수 불일치")
    balcony = site["balcony"]
    by_type = balcony["byType"] or {}
    if set(by_type).difference(types):
        errors.append("발코니 확장비에 타입표에 없는 타입 존재")
    if balcony["all"] == "무상" and any(value not in (None, "0원") for value in by_type.values()):
        errors.append("전 타입 무상 발코니에 유상 금액 존재")
    if balcony["all"] == "유상" and "0원" in by_type.values():
        errors.append("전 타입 유상 발코니에 무상 금액 존재")
    for option in site["options"] or []:
        if set(option["applicableTypes"] or []).difference(types):
            errors.append(f"유상옵션 '{option['name']}' 적용 타입 오류")


def contains_markup(value):
    if isinstance(value, dict):
        return any(contains_markup(v) for v in value.values())
    if isinstance(value, list):
        return any(contains_markup(v) for v in value)
    # 기존 대시보드는 일부 텍스트를 innerHTML에서 사용한다.
    return isinstance(value, str) and "<" in value


def validate_file(path, root=ROOT, check_existing=True):
    site = read(path)
    schema = json.loads((ROOT / "schemas/site.schema.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)
    errors = [f"{error.json_path}: {error.message}" for error in validator.iter_errors(site)]
    if errors:
        return errors
    if contains_markup(site):
        errors.append("HTML 태그 시작 문자(<)는 화면용 문자열에 사용할 수 없음")
    if path.name != f"{site['id']}.json":
        errors.append("파일명은 <id>.json이어야 함")
    audit = site["registration"]
    page_count = audit["pageCount"]
    reviewed = sorted(audit["reviewedPages"])
    if len(reviewed) != page_count or any(page != i for i, page in enumerate(reviewed, 1)):
        errors.append("전체 PDF 페이지 검토 기록 불일치")
    evidence = audit["evidence"]
    required = {"identity", "location", "building", "unitMix", "floorPrices", "loan",
                "downPayment", "remainder", "balcony", "options"}
    if audit["publishedMetrics"] is not None:
        required.add("publishedMetrics")
    if required.difference(evidence):
        errors.append(f"근거 누락: {', '.join(sorted(required.difference(evidence)))}")
    sources = [*evidence.values(), *(row["source"] for row in audit["floorPrices"]),
               *(row["source"] for row in site["options"] or [])]
    if any(page > page_count for source in sources for page in source["pages"]):
        errors.append("원문 범위를 벗어난 근거 페이지")
    if any(not source["note"].strip() for source in sources):
        errors.append("빈 근거 설명")
    types = calculations(site, errors)
    verify_terms(site, types, errors)
    if check_existing:
        errors.extend(check_duplicates(site, path, root))
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", type=Path, nargs="+")
    args = parser.parse_args()

    failed = False
    for path in args.files:
        try:
            errors = validate_file(path)
        except (OSError, ValueError, ArithmeticError) as exc:
            errors = [str(exc)]
        for error in errors:
            print(f"{path}: {error}", file=sys.stderr)
        if not errors:
            print(f"{path}: 검증 통과")
        failed |= bool(errors)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
