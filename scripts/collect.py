#!/usr/bin/env python3
"""온배수 현황 수집기 (표준 라이브러리만 사용).

4개 본부(genName=WS/KR/YK/UJ)의 현재값을 조회해
  <out>/data/YYYY-MM-DD.csv   일 단위 누적 이력 (중복 행·오래된 값은 저장하지 않음)
  <out>/latest.json           본부별 최신값과 상태 (화면용)
을 갱신한다. 일부 본부가 실패해도 성공한 본부는 저장하고, 호출 실패가 있으면 종료코드 1을 반환한다.

오래된 값(stale): 항목 시각이 현재보다 STALE_MINUTES 분을 넘게 지났거나 시각을 해석할 수 없는 항목.
  - CSV 이력에는 저장하지 않는다 (예: 갱신이 중단된 본부의 고정값 0 이 이력에 섞이지 않게).
  - latest.json 에는 stale=true 로 표시해 남긴다. 화면은 stale 항목의 값을 현재값처럼 보이면 안 된다.
  - 데이터 상태이므로 수집기 실패로 보지 않는다(종료코드 0). 로그에는 경고를 남긴다.

주의: 이 저장소는 공개될 예정이므로 로그도 공개된다.
인증키와 그 인코딩 변형은 ::add-mask:: 로 가리고, 키가 든 URL은 출력하지 않는다.
"""
import argparse
import csv
import datetime as dt
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

BASE = "https://apis.data.go.kr/B552041/inoutwater/getinoutwater"
PLANTS = {"WS": "월성", "KR": "고리", "YK": "한빛", "UJ": "한울"}
FIELDS = ["collected_at_utc", "plant", "time_kst", "name", "expl", "value"]
ITEM_TAGS = ("expl", "name", "time", "value")
TIMEOUT = 15
RETRIES = 2
STALE_MINUTES = 60
PROBE_MAX_STALE_DAYS = 7      # 이보다 오래 멈춘 본부(예: 고리 07-07)는 자동 진단하지 않는다
MAINTENANCE_GRACE_MINUTES = 60        # 점검 종료 예정 후 이 시간이 지나도 복구되지 않으면 다시 실패로 알린다
MAINTENANCE_UNKNOWN_END_HOURS = 24   # 종료 시각을 모르면 감지 후 이 시간까지만 점검으로 본다
EXIT_MAINTENANCE = 3
EXIT_DEFERRED = 4             # 연속 실패 횟수가 알림 기준 미만(일시 오류로 판단해 실패 알림 보류)
DEFAULT_ALERT_AFTER = 1       # 기본은 1회 실패 시 즉시 알림(워크플로 최종 시도에서는 --alert-after 3 사용)
PROBE_REUSE_MINUTES = 60      # 같은 상태의 진단 결과는 이 시간 동안 재사용한다(호출 절약)
KST = dt.timezone(dt.timedelta(hours=9))
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")


def mask_key(key):
    variants = {key, urllib.parse.quote(key, safe=""), urllib.parse.quote_plus(key),
                urllib.parse.unquote(key)}
    secrets = [v for v in variants if v]
    for v in secrets:
        print(f"::add-mask::{v}")
    return secrets


def scrub(text, secrets):
    for s in secrets:
        text = text.replace(s, "***")
    return text


class ConnectionFailure(RuntimeError):
    """네트워크 연결 실패·타임아웃(HTTP 응답 자체를 받지 못한 경우). 막힌 러너 조기 판정에 쓴다."""


def fetch_xml(key, plant, secrets, sleep=time.sleep, extra=None, headers=None, retries=None):
    """본부 하나를 조회해 XML 텍스트를 반환. 재시도 후에도 실패하면 RuntimeError(연결 실패는 ConnectionFailure).
    extra/headers/retries 는 자동 진단 전용(기본 파라미터 덮어쓰기·추가, 요청 헤더, 재시도 횟수)."""
    params = [("serviceKey", key), ("genName", plant), ("pageNo", "1"), ("numOfRows", "10")]
    for k, v in (extra or {}).items():
        params = [(pk, pv) for pk, pv in params if pk != k] + [(k, v)]
    url = BASE + "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    req_headers = {"User-Agent": "npp-discharge-collector/0.1"}
    req_headers.update(headers or {})
    req = urllib.request.Request(url, headers=req_headers)
    attempts = retries or RETRIES
    last = ""
    is_conn = False
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
            is_conn = False
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
            last = scrub(f"연결 실패: {getattr(e, 'reason', e)}", secrets)
            is_conn = True
        print(f"  [{plant}] 시도 {attempt}/{attempts} 실패: {last}")
        if attempt < attempts:
            sleep(5 * attempt)
    raise (ConnectionFailure if is_conn else RuntimeError)(last)


def describe_body(text):
    """형식이 이상한 응답(예: HTML 안내·차단 페이지)을 사람이 알아볼 수 있게 요약한다: <title> + 본문 글자 앞부분."""
    title = re.search(r"<title[^>]*>(.*?)</title>", text, re.S | re.I)
    body = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.S | re.I)
    body = re.sub(r"<[^>]+>", " ", body)
    body = " ".join(body.split())
    head = " ".join(title.group(1).split()) if title else "-"
    return f"title={head!r} 본문={body[:300]!r}"


class MaintenanceNotice(ValueError):
    """XML 대신 제공기관의 시스템 점검 안내 HTML 이 온 경우. start/end 는 'YYYY-MM-DD HH:MM'(KST) 또는 None."""

    def __init__(self, message, start=None, end=None):
        super().__init__(message)
        self.start = start
        self.end = end


_DATE = r"(\d{4})\s*년\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일(?:\s*\([^)]*\))?\s*(\d{1,2}):(\d{2})"
WINDOW_RE = re.compile(_DATE + r"\s*[~∼～-]\s*" + _DATE)


def _kst_text(y, mo, d, hh, mm):
    """24:00 은 다음 날 00:00 으로 바꿔 'YYYY-MM-DD HH:MM' 문자열을 만든다."""
    t = dt.datetime(int(y), int(mo), int(d)) + dt.timedelta(hours=int(hh), minutes=int(mm))
    return t.strftime("%Y-%m-%d %H:%M")


def parse_maintenance(text):
    """HTML 이 점검 안내면 MaintenanceNotice 를, 아니면 None 을 반환한다."""
    head = text.lstrip()[:200].lower()
    if not (head.startswith("<!doctype html") or head.startswith("<html")):
        return None
    desc = describe_body(text)
    body = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.S | re.I)
    body = " ".join(re.sub(r"<[^>]+>", " ", body).split())
    if "점검" not in body:
        return None
    start = end = None
    m = WINDOW_RE.search(body)
    if m:
        g = m.groups()
        try:
            start, end = _kst_text(*g[0:5]), _kst_text(*g[5:10])
        except ValueError:
            start = end = None
    return MaintenanceNotice(f"제공기관 시스템 점검 안내 {desc}", start, end)


def parse(text):
    """XML → item dict 리스트. 정상 코드가 아니거나 item이 없으면 ValueError."""
    notice = parse_maintenance(text)
    if notice is not None:
        raise notice
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise ValueError(f"XML 해석 실패: {e}") from e
    code = (root.findtext("header/resultCode") or "").strip()
    msg = (root.findtext("header/resultMsg") or "").strip()
    if code != "00":
        if not code:
            # 공공데이터포털 게이트웨이 오류(인증키 만료·미등록, 호출 한도 초과 등)는 header 가 아니라
            # cmmMsgHeader 로 온다. 원인을 알 수 있게 그 내용을 오류 문구에 담는다.
            gw = {t: (root.findtext(f".//{t}") or "").strip() for t in ("errMsg", "returnAuthMsg", "returnReasonCode")}
            if any(gw.values()):
                raise ValueError("게이트웨이 오류 " + " ".join(f"{k}={v}" for k, v in gw.items() if v))
            raise ValueError(f"resultCode=- 응답 형식 이상: {describe_body(text)}")
        raise ValueError(f"resultCode={code or '-'} resultMsg={msg or '-'}")
    items = [{t: (it.findtext(t) or "").strip() for t in ITEM_TAGS}
             for it in root.findall("body/items/item")]
    if not items:
        raise ValueError("item 이 비어 있음")
    return items


def classify(items, now, stale_minutes):
    """각 항목에 age_minutes(경과 분, 해석 불가면 None)와 stale 여부를 붙인다."""
    out = []
    for it in items:
        try:
            t = dt.datetime.strptime(it["time"], "%Y-%m-%d %H:%M").replace(tzinfo=KST)
            age = int((now - t).total_seconds() // 60)
        except ValueError:
            age = None
        stale = age is None or age > stale_minutes
        out.append({**it, "age_minutes": age, "stale": stale})
    return out


def plant_status(items):
    stale = sum(1 for i in items if i["stale"])
    if stale == 0:
        return "ok"
    return "stale" if stale == len(items) else "partial_stale"


PROBE_VARIANTS = [
    ("B numOfRows=9", {"numOfRows": "9"}, None),
    ("C _=타임스탬프", "ts", None),                     # 호출 시점에 값 생성(캐시 키를 바꾸는 용도)
    ("D no-cache 헤더", {}, {"Cache-Control": "no-cache", "Pragma": "no-cache"}),
    ("E 기준 재호출", {}, None),                        # 시간에 따른 자연 갱신과 구분하기 위한 재호출
]


def newest_time(items):
    times = [i["time"] for i in items if i.get("time")]
    return max(times) if times else None


def probe_verdict(baseline, variants):
    """멈춘 본부가 원천 문제인지 게이트웨이 캐시인지 판정한다.
    - cache  : 호출 방식을 바꾼 변형이, 기준과 같은 주소 재호출(E) 중 더 최근 값보다도 최근 시각을 줌
    - updated: 같은 주소로 다시 불렀더니 새 값이 옴(자연 갱신. 캐시 TTL 만료와는 구분 불가)
    - source : 모든 변형이 같은 옛 시각 → 원천 쪽 갱신 정지
    - error  : 비교할 정상 응답 없음"""
    valid = {label: v for label, v in variants.items() if v}
    if not valid:
        return "error"
    repeat = variants.get("E 기준 재호출")
    ref = max(baseline, repeat) if repeat else baseline
    if any(v > ref for label, v in valid.items() if not label.startswith("E ")):
        return "cache"
    if repeat and repeat > baseline:
        return "updated"
    return "source"


def run_probe(key, code, secrets, baseline, probe_fetcher, checked_at, sleep=time.sleep):
    variants = {}
    for label, extra, headers in PROBE_VARIANTS:
        if extra == "ts":
            extra = {"_": str(int(time.time() * 1000))}
        try:
            variants[label] = newest_time(parse(probe_fetcher(key, code, secrets, extra, headers)))
        except (RuntimeError, ValueError):
            variants[label] = None
        sleep(1)
    return {"checked_at_utc": checked_at, "baseline": baseline, "variants": variants,
            "verdict": probe_verdict(baseline, variants)}


def probe_reusable(prior, baseline, now):
    """직전 진단이 같은 상태(같은 최신 시각)이고 PROBE_REUSE_MINUTES 안이면 재사용한다."""
    if not prior or prior.get("baseline") != baseline:
        return False
    try:
        at = dt.datetime.strptime(prior["checked_at_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except (KeyError, ValueError):
        return False
    return (now - at).total_seconds() < PROBE_REUSE_MINUTES * 60


def load_latest(out):
    path = os.path.join(out, "latest.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"plants": {}}


PROBE_TEXT = {
    "source": "원천 쪽 갱신 정지(호출 방식을 바꿔도 같은 시각)",
    "cache": "캐시 의심(호출 방식을 바꾸면 더 최근 시각이 나옴)",
    "updated": "시험 도중 새 값 도착(자연 갱신)",
    "error": "판정 불가(정상 응답 부족)",
}


def day_of(item, fallback):
    return item["time"][:10] if DATE_RE.match(item["time"]) else fallback


def load_keys(path):
    if not os.path.exists(path):
        return set()
    with open(path, newline="", encoding="utf-8-sig") as f:
        return {(r["plant"], r["name"], r["time_kst"]) for r in csv.DictReader(f)}


def append_rows(out, plant, items, collected_utc, kst_today):
    """신규 행만 일 단위 CSV에 추가하고 추가된 행 수를 반환."""
    data_dir = os.path.join(out, "data")
    added = 0
    by_day = {}
    for it in items:
        by_day.setdefault(day_of(it, kst_today), []).append(it)
    for day, day_items in by_day.items():
        path = os.path.join(data_dir, f"{day}.csv")
        existing = load_keys(path)
        new = os.path.exists(path)
        rows = [it for it in day_items if (plant, it["name"], it["time"]) not in existing]
        if not rows:
            continue
        os.makedirs(data_dir, exist_ok=True)
        with open(path, "a" if new else "w", newline="", encoding="utf-8" if new else "utf-8-sig") as f:
            w = csv.writer(f)
            if not new:
                w.writerow(FIELDS)
            for it in rows:
                w.writerow([collected_utc, plant, it["time"], it["name"], it["expl"], it["value"]])
        added += len(rows)
    return added


def update_latest(out, results, errors, collected_utc, stale_minutes=STALE_MINUTES, probes=None, maintenance=None,
                  consecutive_failures=0):
    os.makedirs(out, exist_ok=True)
    path = os.path.join(out, "latest.json")
    latest = {"plants": {}}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                latest = json.load(f)
        except (OSError, ValueError):
            latest = {"plants": {}}
    latest["updated_at_utc"] = collected_utc
    latest["stale_after_minutes"] = stale_minutes
    plants = latest.setdefault("plants", {})
    for code, items in results.items():
        plants[code] = {"name": PLANTS[code], "fetched_at_utc": collected_utc, "error": None,
                        "status": plant_status(items), "items": items}
        if probes and code in probes:
            plants[code]["probe"] = probes[code]      # 멈춘 본부의 자동 진단 결과(화면은 사용하지 않음)
    for code, err in errors.items():
        entry = plants.setdefault(code, {"name": PLANTS[code], "items": []})
        # 이전에 받은 값(items)은 보존하되, 호출 실패 상태임을 표시한다.
        entry["error"] = err
        entry["status"] = "error"
    # 점검 중이면 안내를 남기고, 한 곳이라도 정상 수신하면 지운다(화면이 안내 배너를 띄운다).
    if maintenance:
        latest["maintenance"] = maintenance
    else:
        latest.pop("maintenance", None)
    if consecutive_failures > 0:
        latest["consecutive_failures"] = consecutive_failures
    else:
        latest.pop("consecutive_failures", None)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(latest, f, ensure_ascii=False, indent=2)
        f.write("\n")


def detect_maintenance(results, errors, notices, prior, collected_utc):
    """제공기관 점검 상태를 판정한다. 한 곳이라도 정상 수신했으면 점검이 아니다(None).
    - 전부 실패이고 점검 안내가 한 번이라도 왔으면 점검 중(안내 문구의 일시를 기록)
    - 전부 연결 실패(점검 중 일부 요청은 응답 없이 끊김)뿐이고 직전에 점검 중이었으면 그 상태를 이어간다
    detected_at_utc 는 점검 감지가 처음 된 시각을 유지한다."""
    if results or not errors:
        return None
    if notices:
        n = next(iter(notices.values()))
        info = {"detected_at_utc": collected_utc, "start_kst": n.start, "end_kst": n.end,
                "message": "제공기관 시스템 점검"}
        if prior and prior.get("detected_at_utc"):
            info["detected_at_utc"] = prior["detected_at_utc"]
        return info
    return prior or None


def maintenance_expired(info, now):
    """점검 종료 예정 시각 + MAINTENANCE_GRACE_MINUTES 를 넘기면(종료 시각을 모르면 감지 후 24시간) True.
    이때부터는 다시 실패로 알린다(점검이 끝났는데도 복구되지 않은 것)."""
    if not info:
        return False
    if info.get("end_kst"):
        try:
            end = dt.datetime.strptime(info["end_kst"], "%Y-%m-%d %H:%M").replace(tzinfo=KST)
            return now > end + dt.timedelta(minutes=MAINTENANCE_GRACE_MINUTES)
        except ValueError:
            pass
    try:
        at = dt.datetime.strptime(info["detected_at_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except (KeyError, ValueError):
        return True
    return now > at + dt.timedelta(hours=MAINTENANCE_UNKNOWN_END_HOURS)


def run(key, out, fetcher=fetch_xml, sleep=time.sleep, now=None, stale_minutes=STALE_MINUTES, probe_fetcher=None):
    """수집 1회 실행. (신규 행 수, 호출 실패 본부 dict) 반환.
    probe_fetcher 가 있으면, 모든 항목이 멈춘 본부(최근 PROBE_MAX_STALE_DAYS 일 이내)를 호출 방식을 바꿔 다시 조회해
    원천 문제인지 캐시인지 판정하고 latest.json 의 probe 에 남긴다(진단 실패는 수집 실패로 보지 않는다)."""
    secrets = mask_key(key)
    now = now or dt.datetime.now(dt.timezone.utc)
    collected_utc = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    kst_today = now.astimezone(KST).strftime("%Y-%m-%d")
    results, errors, total_new, probes, notices = {}, {}, 0, {}, {}
    prior_latest = load_latest(out)
    prior_plants = prior_latest.get("plants", {})
    plant_items = list(PLANTS.items())
    for idx, (code, name) in enumerate(plant_items):
        try:
            items = classify(parse(fetcher(key, code, secrets)), now, stale_minutes)
        except (RuntimeError, ValueError) as e:
            errors[code] = scrub(str(e), secrets)
            if isinstance(e, MaintenanceNotice):
                notices[code] = e
            print(f"[{name}({code})] 호출 실패: {errors[code]}")
            if isinstance(e, ConnectionFailure) and not results and idx == 0:
                print(f"::warning::{name}({code}) 연결 실패로 이 러너에서는 API 도달이 어렵다고 판단해 나머지 본부 조회를 생략한다.")
                for rest_code, _ in plant_items[idx + 1:]:
                    errors[rest_code] = f"조기 종료({code} 연결 실패): {errors[code]}"
                break
        else:
            fresh = [i for i in items if not i["stale"]]
            added = append_rows(out, code, fresh, collected_utc, kst_today)
            results[code] = items
            total_new += added
            status = plant_status(items)
            times = sorted({i["time"] for i in items})
            print(f"[{name}({code})] 상태={status}, item {len(items)}개, 시각 {', '.join(times)}, 신규 {added}행")
            if status != "ok":
                print(f"::warning::{name}({code}) 수신 지연/중단: 항목 시각이 {stale_minutes}분 넘게 지났거나 해석 불가 "
                      f"(최신 시각 {times[-1]})")
            for i in items:
                mark = " [오래됨]" if i["stale"] else ""
                print(f"    {i['name']:<12} {i['expl']:<12} {i['time']}  값={i['value'] or '(빈 값)'}{mark}")
            ages = [i["age_minutes"] for i in items if i["age_minutes"] is not None]
            if probe_fetcher is not None and status == "stale" and ages and min(ages) <= PROBE_MAX_STALE_DAYS * 1440:
                baseline = newest_time(items)
                prior = (prior_plants.get(code) or {}).get("probe")
                if probe_reusable(prior, baseline, now):
                    probes[code] = prior
                    print(f"  [진단] {name}({code}): 직전 진단 재사용 - {PROBE_TEXT.get(prior.get('verdict'), '?')}")
                else:
                    probes[code] = run_probe(key, code, secrets, baseline, probe_fetcher, collected_utc, sleep)
                    pv = probes[code]
                    line = f"  [진단] {name}({code}): {PROBE_TEXT[pv['verdict']]} | 기준 {baseline} | " + \
                           ", ".join(f"{k}={v or '실패'}" for k, v in pv["variants"].items())
                    print(("::warning::" if pv["verdict"] == "cache" else "") + line)
        sleep(1)
    maintenance = detect_maintenance(results, errors, notices, prior_latest.get("maintenance"), collected_utc)
    if not errors or (maintenance and not maintenance_expired(maintenance, now)):
        consecutive_failures = 0
    else:
        consecutive_failures = int(prior_latest.get("consecutive_failures") or 0) + 1
    update_latest(out, results, errors, collected_utc, stale_minutes, probes, maintenance,
                  consecutive_failures=consecutive_failures)
    return total_new, errors


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data-out", help="결과 저장 디렉터리")
    ap.add_argument("--stale-minutes", type=int, default=STALE_MINUTES,
                    help="이 시간(분)보다 오래된 항목은 이력에 저장하지 않고 stale 로 표시")
    ap.add_argument("--alert-after", type=int, default=DEFAULT_ALERT_AFTER,
                    help="연속 실패 횟수가 이 값 이상일 때만 종료코드 1 반환 (미만이면 종료코드 4로 알림 보류)")
    args = ap.parse_args(argv)
    key = os.environ.get("DATA_GO_KR_SERVICE_KEY", "").strip()
    if not key:
        print("오류: 환경변수 DATA_GO_KR_SERVICE_KEY 가 비어 있다.")
        return 1
    def probe_fetch(k, code, secrets, extra, headers):
        return fetch_xml(k, code, secrets, extra=extra, headers=headers, retries=1)   # 진단은 재시도 없이 1회

    total_new, errors = run(key, args.out, stale_minutes=args.stale_minutes, probe_fetcher=probe_fetch)
    print(f"완료: 신규 {total_new}행, 호출 실패 본부 {len(errors)}곳")
    if not errors:
        return 0
    latest = load_latest(args.out)
    info = latest.get("maintenance")
    now = dt.datetime.now(dt.timezone.utc)
    if info and not maintenance_expired(info, now):
        window = f"{info.get('start_kst') or '?'} ~ {info.get('end_kst') or '종료 시각 미상'} (KST)"
        print(f"::notice::제공기관 시스템 점검 중으로 판단해 실패 알림을 생략한다. 점검 일시: {window}")
        return EXIT_MAINTENANCE
    if info:
        print("::error::점검 종료 예정 시각이 지났는데도 호출이 복구되지 않았다.")
    streak = int(latest.get("consecutive_failures") or 1)
    if args.alert_after > 1 and streak < args.alert_after:
        print(f"::warning::연속 수집 실패 {streak}/{args.alert_after}회: 일시 오류로 판단해 실패 알림을 보류한다.")
        return EXIT_DEFERRED
    if args.alert_after > 1:
        print(f"::error::연속 수집 실패 {streak}회(알림 기준 {args.alert_after}회 이상): 실패 알림을 발생시킨다.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
