#!/usr/bin/env python3
"""
입주자모집공고 DB — incoming 처리 + index.json 전체 재생성

동작 순서
  1. incoming/*.json  →  data/sites/{id}.json 저장 (기존 파일과 병합, 유실 방지)
  2. data/sites/*.json 전체 정규화 (중도금 표기·발코니 단위·null 방어)
  3. data/sites/ 전체 스캔 → data/index.json 재생성 (기존 큐레이션 값 보존)
  4. 파일 수 ↔ index 등록 수 검증 (불일치 시 exit 1)

사용법
  python scripts/process_incoming.py            # incoming 처리 + 재생성 + 검증
  python scripts/process_incoming.py --check    # 파일 변경 없이 검증만
"""
import copy
import glob
import json
import os
import re
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INCOMING_DIR = os.path.join(ROOT, 'incoming')
UNPROCESSED_DIR = os.path.join(INCOMING_DIR, '_unprocessed')
SITES_DIR = os.path.join(ROOT, 'data', 'sites')
INDEX_PATH = os.path.join(ROOT, 'data', 'index.json')

KST = timezone(timedelta(hours=9))
PYEONG = 3.3058

# index.html 이 읽는 필드 (기존 index.json 스키마와 동일 순서)
INDEX_FIELDS = [
    'id', 'name', 'sido', 'sigungu', 'district', 'units', 'moveIn',
    'avgPyeong', 'kookmin84Ratio', 'loanType', 'loanRatio', 'downPaymentGrade',
    'developer', 'trust', 'constructor', 'regulated', 'resaleRestriction',
    'totalRevenueEok', 'balconyType', 'balconyPrice84', 'balconyByType',
    'balconyNote', 'downPaymentRatio', 'downPaymentStructure', 'noticeDate',
    'brand', 'location', 'avgPyeongPrice',
]
# null 이면 화면에서 "null" 문자열이 찍히거나 .length 등에서 오류가 나는 필드 → 기본값
STR_DEFAULTS = {'name': None, 'sido': '', 'sigungu': '', 'moveIn': '', 'noticeDate': ''}
NUM_REQUIRED = ['units', 'avgPyeong', 'kookmin84Ratio']   # KPI·차트·정렬 산식에 쓰임
BOOL_FIELDS = ['regulated', 'resaleRestriction', 'balconyByType']


# ───────────────────────── 공통 유틸 ─────────────────────────
def load_json(path):
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)


def dump_json(obj, path):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write('\n')
    os.replace(tmp, path)          # 원자적 교체 — 중간 실패 시 기존 파일 보존


def first(*vals):
    for v in vals:
        if v is not None and v != '':
            return v
    return None


def g(d, *path):
    for p in path:
        if not isinstance(d, dict):
            return None
        d = d.get(p)
    return d


def num(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    s = re.sub(r'[^\d.\-]', '', str(v))
    try:
        return float(s) if '.' in s else int(s)
    except ValueError:
        return None


def deep_merge(old, new):
    """new 우선. 단, new 의 null / 누락 키는 old 값 유지 (데이터 유실 방지)."""
    if not isinstance(old, dict) or not isinstance(new, dict):
        return copy.deepcopy(new if new is not None else old)
    out = copy.deepcopy(old)
    for k, v in new.items():
        if v is None and out.get(k) is not None:
            continue
        out[k] = deep_merge(out.get(k), v) if isinstance(v, dict) else copy.deepcopy(v)
    return out


# ───────────────────────── 정규화 규칙 ─────────────────────────
def normalize_loan_type(v):
    """'중도금무이자' / '무이자(중도금)' → '무이자', '이자후불' → '이자후불제'"""
    if not v or not isinstance(v, str):
        return v
    if '무이자' in v:
        return '무이자'
    if '이자후불' in v:
        return '이자후불제'
    if '유이자' in v:
        return '일반 유이자'
    return v.strip()


def to_manwon(v):
    """발코니 확장비 → 만원(int). '21,450,000원'·21450000 → 2145, '2,000만원'·2000 → 2000"""
    if v is None or isinstance(v, bool):
        return None
    s = str(v).strip()
    if not s:
        return None
    if '만' in s:
        m = re.search(r'(\d[\d,]*(?:\.\d+)?)\s*만', s)
        if m:
            return round(float(m.group(1).replace(',', '')))
    n = num(s)
    if n is None:
        return None
    if '원' in s or n >= 100000:     # 원 단위
        return round(n / 10000)
    return round(n)                   # 이미 만원 단위


def manwon_str(n):
    return '0원' if n == 0 else f'{n:,}만원'


BALCONY_META_KEYS = {'all', 'byType', 'developerView', 'vatNote', 'note', 'type'}


def normalize_balcony(bal):
    """site JSON 발코니를 {all, byType{타입: 'N만원'}, ...} 로 통일. 값 단위는 만원."""
    if not isinstance(bal, dict):
        return bal
    out = copy.deepcopy(bal)
    by = out.get('byType')
    flat = {k: v for k, v in out.items() if k not in BALCONY_META_KEYS}
    if not by and flat:                       # 플랫 구조 {"84A": 1990, ...} → byType
        by = flat
        for k in flat:
            out.pop(k)
    if isinstance(by, dict) and by:
        conv = {}
        for t, v in by.items():
            mw = to_manwon(v)
            won = num(v) if ('원' in str(v) and '만' not in str(v)) or (isinstance(v, (int, float)) and v >= 100000) else None
            if mw is None or (won is not None and won % 10000):
                conv[t] = v           # 만원 미만 단위가 있으면 원값 보존(반올림 손실 방지)
            else:
                conv[t] = manwon_str(mw)
        out['byType'] = conv
        if not out.get('all'):
            vals = [to_manwon(v) for v in by.values()]
            out['all'] = '무상' if all(x == 0 for x in vals if x is not None) else '유상'
    return out


def normalize_site(site):
    """site.html 렌더링 오류를 유발하는 표기/단위/null 을 데이터 단에서 정리."""
    s = copy.deepcopy(site)
    for path in (('loan', 'type'), ('downPayment', 'loanType')):
        parent = g(s, *path[:-1])
        if isinstance(parent, dict) and parent.get(path[-1]):
            parent[path[-1]] = normalize_loan_type(parent[path[-1]])
    if s.get('loanType'):
        s['loanType'] = normalize_loan_type(s['loanType'])
    if 'registration' not in s and isinstance(s.get('balcony'), dict):
        s['balcony'] = normalize_balcony(s['balcony'])

    # unitMix: type.startsWith / 가격 연산에서 null 이 터지지 않도록
    for key in ('unitMix', 'unitTypes'):
        rows = s.get(key)
        if not isinstance(rows, list):
            continue
        for u in rows:
            if not isinstance(u, dict):
                continue
            if u.get('type') is None:
                u['type'] = ''
            elif not isinstance(u['type'], str):
                u['type'] = str(u['type'])
            if u.get('units') is None:
                u['units'] = 0
    if not s.get('name'):
        s['name'] = s.get('id', '')
    return s


# ───────────────────────── index 엔트리 산출 ─────────────────────────
def unit_rows(site):
    rows = site.get('unitMix') or site.get('unitTypes') or []
    return [u for u in rows if isinstance(u, dict)]


def calc_avg_pyeong(site):
    tot_price = tot_area = 0
    for u in unit_rows(site):
        n = num(u.get('units')) or 0
        p = num(first(u.get('avgPrice'), u.get('unitAvgPrice')))
        a = num(first(u.get('supply'), u.get('supplyM2')))
        if n and p and a:
            tot_price += p * n
            tot_area += a * n
    return round(tot_price / (tot_area / PYEONG)) if tot_area else None


def calc_k84(site):
    tot = k = 0
    for u in unit_rows(site):
        n = num(u.get('units')) or 0
        e = num(first(u.get('exclusive'), u.get('exclusiveM2')))
        tot += n
        if e is not None and e <= 85:
            k += n
    return round(k / tot * 100, 1) if tot else None


def balcony_fields(site):
    bal = normalize_balcony(site.get('balcony')) if isinstance(site.get('balcony'), dict) else {}
    by = bal.get('byType') or {}
    all_ = bal.get('all') or ''
    btype = '무상' if '무상' in all_ else ('유상' if (all_ or by) else None)
    p84 = None
    if btype == '유상' and by:
        key = '84A' if '84A' in by else next((k for k in by if str(k).startswith('84')), None)
        if key:
            p84 = to_manwon(by[key])
    return {
        'balconyType': btype,
        'balconyPrice84': p84,
        'balconyByType': len(by) > 1 if btype == '유상' else False,
        'balconyNote': '전타입 무상' if btype == '무상' else ('유상' if btype else None),
    }


def dp_ratio(site):
    dp = site.get('downPayment') or {}
    r = first(dp.get('ratio'), dp.get('totalRatio'), site.get('downPaymentRatio'))
    if r is not None:
        return num(r)
    st = dp.get('structure') or site.get('downPaymentStructure') or ''
    m = re.match(r'^\s*(\d+)%', st) or re.search(r'계약금\s*(\d+)%', st)
    return int(m.group(1)) if m else None


def derive_entry(site):
    loc = site.get('location') or {}
    bld = site.get('building') or {}
    pr = site.get('pricing') or {}
    loan = site.get('loan') or {}
    dp = site.get('downPayment') or {}
    pt = site.get('parties') or {}
    units_sum = sum(num(u.get('units')) or 0 for u in unit_rows(site)) or None
    avg = first(num(pr.get('avgPyeongPrice')), num(site.get('avgPyeong')), calc_avg_pyeong(site))
    trust = pt.get('trust')
    if isinstance(trust, dict):
        trust = trust.get('name')
    e = {
        'id': site.get('id'),
        'name': site.get('name'),
        'sido': loc.get('sido'),
        'sigungu': loc.get('sigungu'),
        'district': first(loc.get('district'), loc.get('dong'), loc.get('block')),
        'units': first(num(bld.get('totalUnits')), num(bld.get('units')), num(site.get('units')), units_sum),
        'moveIn': first(bld.get('moveIn'), site.get('moveIn'), g(site, 'schedule', 'moveIn')),
        'avgPyeong': avg,
        'kookmin84Ratio': first(num(pr.get('kookmin84Ratio')), num(site.get('kookmin84Ratio')), calc_k84(site)),
        'loanType': normalize_loan_type(first(loan.get('type'), dp.get('loanType'), site.get('loanType'))),
        'loanRatio': num(first(loan.get('ratio'), dp.get('loanRatio'), site.get('loanRatio'))),
        'downPaymentGrade': first(dp.get('grade'), site.get('downPaymentGrade')),
        'developer': first(pt.get('developer'), site.get('developer')),
        'trust': trust,
        'constructor': first(pt.get('constructor'), site.get('constructor') if isinstance(site.get('constructor'), str) else None),
        'regulated': first(site.get('regulated'), bld.get('regulated')),
        'resaleRestriction': first(site.get('transferRestriction'), site.get('resaleRestriction'), bld.get('resaleRestriction')),
        'totalRevenueEok': num(first(pr.get('totalRevenueEok'), site.get('totalRevenueEok'))),
        'downPaymentRatio': dp_ratio(site),
        'downPaymentStructure': first(dp.get('structure'), site.get('downPaymentStructure')),
        'noticeDate': first(site.get('noticeDate'), g(site, 'schedule', 'noticeDate')),
        'brand': site.get('brand'),
        'location': copy.deepcopy(loc) if loc else None,
        'avgPyeongPrice': avg,
    }
    if 'registration' in site:
        bal = site['balcony']
        by_type = bal['byType'] or {}
        raw84 = by_type.get('84A') if '84A' in by_type else next(
            (value for key, value in by_type.items() if key.startswith('84')), None)
        e.update({
            'registrationVersion': 1,
            'units': bld.get('totalUnits'),
            'avgPyeong': pr['avgPyeongPrice'],
            'avgPyeongPrice': pr['avgPyeongPrice'],
            'kookmin84Ratio': pr['kookmin84Ratio'],
            'downPaymentRatio': dp['ratio'],
            'remainderRatio': site['remainder']['ratio'],
            'balconyType': bal['all'],
            'balconyPrice84': to_manwon(raw84),
            'balconyByType': len(by_type) > 1,
            'balconyNote': bal.get('note'),
        })
        if 'financedRatio' in loan:
            e['financedRatio'] = loan['financedRatio']
    else:
        e.update(balcony_fields(site))
    return e


def finalize_entry(e, warnings):
    """표기 통일 + null 방어 + 필드 순서 고정."""
    out = {k: e.get(k) for k in INDEX_FIELDS}
    # 기존 엔트리의 추가 필드(수기 보강분)는 뒤에 그대로 보존
    for k, v in e.items():
        if k not in out:
            out[k] = v
    out['loanType'] = normalize_loan_type(out.get('loanType'))
    if out.get('balconyPrice84') is not None:
        out['balconyPrice84'] = to_manwon(out['balconyPrice84'])
    if out.get('avgPyeongPrice') is None:
        out['avgPyeongPrice'] = out.get('avgPyeong')
    for k, dflt in STR_DEFAULTS.items():
        if out.get(k) is None:
            out[k] = out['id'] if k == 'name' else dflt
    if out.get('registrationVersion') == 1:
        return out
    for k in BOOL_FIELDS:
        out[k] = bool(out.get(k))
    for k in NUM_REQUIRED:
        if not isinstance(out.get(k), (int, float)) or isinstance(out.get(k), bool):
            warnings.append(f"{out['id']}: '{k}' 값 없음 → 0 으로 대체 (원본 JSON 보강 필요)")
            out[k] = 0
    return out


# ───────────────────────── incoming 처리 ─────────────────────────
def process_incoming(index_by_id, log):
    """incoming/*.json → data/sites/{id}.json. 처리된 id 목록 반환."""
    updated = []
    files = sorted(glob.glob(os.path.join(INCOMING_DIR, '*.json')))
    if not files:
        log.append('incoming/ : 처리할 파일 없음')
        return updated
    os.makedirs(SITES_DIR, exist_ok=True)
    for fp in files:
        rel = os.path.relpath(fp, ROOT)
        try:
            site = load_json(fp)
        except Exception as ex:                       # 깨진 JSON → 보관
            _park(fp, f'JSON 파싱 실패: {ex}', log)
            continue
        sid = site.get('id') if isinstance(site, dict) else None
        if not sid or not re.fullmatch(r'[a-z0-9][a-z0-9\-]*', str(sid)):
            _park(fp, "'id' 필드 없음 또는 형식 오류 (영문 소문자·숫자·하이픈)", log)
            continue
        dest = os.path.join(SITES_DIR, f'{sid}.json')
        if os.path.exists(dest):
            merged = deep_merge(load_json(dest), site)
            log.append(f'{rel} → data/sites/{sid}.json (기존 파일과 병합)')
        else:
            merged = site
            log.append(f'{rel} → data/sites/{sid}.json (신규)')
        dump_json(normalize_site(merged), dest)
        os.remove(fp)                                  # 저장 성공 후에만 삭제
        updated.append(sid)
    return updated


def _park(fp, reason, log):
    os.makedirs(UNPROCESSED_DIR, exist_ok=True)
    dest = os.path.join(UNPROCESSED_DIR, os.path.basename(fp))
    shutil.move(fp, dest)
    log.append(f'{os.path.relpath(fp, ROOT)} → 보류({os.path.relpath(dest, ROOT)}): {reason}')


# ───────────────────────── index 재생성 ─────────────────────────
def build_index(old_index, updated_ids, write, log, warnings):
    old_sites = [s for s in old_index.get('sites', []) if isinstance(s, dict) and s.get('id')]
    old_by_id = {}
    for s in old_sites:                               # id 중복 → 첫 엔트리만 유지
        if s['id'] in old_by_id:
            warnings.append(f"기존 index.json 에 id 중복: {s['id']} → 1건만 유지")
            continue
        old_by_id[s['id']] = s

    site_files = sorted(glob.glob(os.path.join(SITES_DIR, '*.json')))
    sites = {}
    for fp in site_files:
        fid = os.path.splitext(os.path.basename(fp))[0]
        try:
            raw = load_json(fp)
        except Exception as ex:
            warnings.append(f'data/sites/{fid}.json JSON 파싱 실패: {ex}')
            continue
        if raw.get('id') != fid:
            warnings.append(f"data/sites/{fid}.json: 내부 id '{raw.get('id')}' ≠ 파일명 → 파일명 기준으로 교정")
            raw['id'] = fid
        norm = normalize_site(raw)
        if write and norm != load_json(fp):
            dump_json(norm, fp)
            log.append(f'data/sites/{fid}.json 정규화(표기·단위·null)')
        sites[fid] = norm

    # 동일 현장 다른 id (단지명+공고일 동일) → 1건만 등록
    seen, aliases = {}, {}
    order = [i for i in old_by_id if i in sites] + [i for i in sites if i not in old_by_id]
    for sid in order:
        s = sites[sid]
        key = (re.sub(r'\s+', '', s.get('name') or ''), s.get('noticeDate') or '')
        if key[0] and key in seen:
            aliases[sid] = seen[key]
        else:
            seen[key] = sid

    entries = []
    for sid in order:
        if sid in aliases:
            continue
        derived = derive_entry(sites[sid])
        old = old_by_id.get(sid)
        if old is None:
            merged = derived
            log.append(f'index 추가: {sid}')
        elif sid in updated_ids:                      # 이번 incoming 갱신분 → 새 값 우선
            merged = {**old, **{k: v for k, v in derived.items() if v is not None}}
            log.append(f'index 갱신: {sid}')
        else:                                          # 기존 큐레이션 값 우선, 빈 칸만 보충
            merged = {**derived, **{k: v for k, v in old.items() if v is not None}}
        entries.append(finalize_entry(merged, warnings))

    orphans = [i for i in old_by_id if i not in sites]
    for i in orphans:
        warnings.append(f'index.json 의 {i} 에 대응하는 data/sites/{i}.json 없음 → 유실 방지 위해 index 엔트리 유지')
        entries.append(finalize_entry(old_by_id[i], warnings))

    new_index = {k: v for k, v in old_index.items() if k != 'sites'}
    new_index['updated'] = old_index.get('updated')
    new_index['sites'] = entries
    return new_index, sites, aliases, orphans


def validate(index, sites, aliases, orphans):
    ids = [s['id'] for s in index['sites']]
    errors = []
    dup = sorted({i for i in ids if ids.count(i) > 1})
    if dup:
        errors.append(f'index.json id 중복: {dup}')
    missing = sorted(set(sites) - set(ids) - set(aliases))
    if missing:
        errors.append(f'index.json 누락: {missing}')
    for s in index['sites']:
        for k in ('name', 'sido'):
            if not s.get(k):
                errors.append(f"{s['id']}: 필수 필드 '{k}' 비어 있음")
    n_files = len(sites)
    n_index = len(ids)
    expected = n_files - len(aliases) + len(orphans)
    print('\n── 검증 ──────────────────────────────')
    print(f'data/sites/ 파일 수        : {n_files}')
    print(f'동일현장 중복 id(제외)     : {len(aliases)}' + (f'  {aliases}' if aliases else ''))
    print(f'파일 없는 index 엔트리(유지): {len(orphans)}' + (f'  {orphans}' if orphans else ''))
    print(f'index.json 등록 현장 수    : {n_index}  (기대값 {expected})')
    if n_index != expected:
        errors.append(f'등록 수 불일치: index {n_index} ≠ 기대 {expected}')
    print('결과: ' + ('OK' if not errors else 'FAIL'))
    return errors


def main():
    check_only = '--check' in sys.argv
    log, warnings = [], []
    old_index = load_json(INDEX_PATH) if os.path.exists(INDEX_PATH) else {'sites': []}
    old_by_id = {s.get('id'): s for s in old_index.get('sites', []) if isinstance(s, dict)}

    # 기존 수동 업로드 형식을 지원하고 PDF 등록 봉투에는 엄격한 검증을 적용한다.
    pending_errors = []
    for fp in sorted(glob.glob(os.path.join(INCOMING_DIR, '*.json'))):
        try:
            candidate = load_json(fp)
        except ValueError:
            continue  # 기존 파싱 실패 격리 동작
        if isinstance(candidate, dict) and 'registration' in candidate:
            from validate_site import validate_file
            try:
                pending_errors.extend(f'{fp}: {error}' for error in validate_file(Path(fp)))
            except (OSError, ValueError, ArithmeticError) as exc:
                pending_errors.append(f'{fp}: {exc}')
    if pending_errors:
        for error in pending_errors:
            print(f' ✗ {error}', file=sys.stderr)
        sys.exit(1)

    updated = [] if check_only else process_incoming(old_by_id, log)
    new_index, sites, aliases, orphans = build_index(old_index, updated, not check_only, log, warnings)

    changed = json.dumps(new_index.get('sites'), sort_keys=True) != json.dumps(old_index.get('sites'), sort_keys=True)
    if changed:
        new_index['updated'] = datetime.now(KST).date().isoformat()
    if not check_only and (changed or not os.path.exists(INDEX_PATH)):
        dump_json(new_index, INDEX_PATH)
        log.append(f"data/index.json 재생성 ({len(new_index['sites'])}개 현장)")

    print('── 처리 로그 ─────────────────────────')
    for l in log or ['변경 없음']:
        print(' ·', l)
    if warnings:
        print('── 경고 ──────────────────────────────')
        for w in warnings:
            print(' !', w)
    if check_only and changed:
        print(' ! index.json 이 data/sites/ 와 동기화되어 있지 않음 (재생성 필요)')

    errors = validate(new_index, sites, aliases, orphans)
    if check_only and changed:
        errors.append('index.json 미동기화')
    for e in errors:
        print(' ✗', e)
    sys.exit(1 if errors else 0)


if __name__ == '__main__':
    main()
