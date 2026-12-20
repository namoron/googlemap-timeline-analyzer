"""
調布市におけるGoogle Maps Timeline分析スクリプト
指定期間のデータを分析:
- 全日数中、調布市にいた日数
- 1日の平均滞在時間
- 調布市に泊まった回数
"""

import json
import sys
import io
from datetime import datetime, time, timedelta, timezone, date
from collections import defaultdict
import re
from bisect import bisect_right

# Windowsでの文字化け対策
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')

# 調布市の大まかな緯度経度範囲
# https://www.city.chofu.tokyo.jp/ を参考に設定
CHOFU_BOUNDS = {
    "lat_min": 35.620,  # 南端
    "lat_max": 35.690,  # 北端
    "lon_min": 139.520, # 西端
    "lon_max": 139.600, # 東端
}

def parse_latlng(latlng_str: str) -> tuple[float, float] | None:
    """
    "35.6896357°, 139.637388°" 形式の文字列をパース
    """
    if not latlng_str:
        return None
    # 度記号を除去してパース
    match = re.match(r"([-\d.]+)°?,\s*([-\d.]+)°?", latlng_str)
    if match:
        lat = float(match.group(1))
        lon = float(match.group(2))
        return lat, lon
    return None


def is_in_chofu(lat: float, lon: float) -> bool:
    """
    座標が調布市内かどうか判定
    """
    return (
        CHOFU_BOUNDS["lat_min"] <= lat <= CHOFU_BOUNDS["lat_max"]
        and CHOFU_BOUNDS["lon_min"] <= lon <= CHOFU_BOUNDS["lon_max"]
    )


def parse_timestamp(ts_str: str) -> datetime | None:
    """
    ISO 8601形式のタイムスタンプをパース
    """
    if not ts_str:
        return None
    try:
        # "2018-03-21T09:00:00.000+09:00" 形式
        return datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
    except ValueError:
        return None


def is_in_range(dt: datetime, start_date: date, end_date: date) -> bool:
    """
    日付が指定範囲内かどうか判定
    """
    return start_date <= dt.date() <= end_date


def split_by_day(start: datetime, end: datetime):
    """
    期間を0時で区切り、(日付, 分) を順に返す（日付は開始時刻のタイムゾーン基準）
    """
    if start.tzinfo:
        end = end.astimezone(start.tzinfo)
    current = start
    while current < end:
        next_midnight = datetime.combine(
            current.date() + timedelta(days=1), time(), current.tzinfo
        )
        piece_end = min(end, next_midnight)
        yield current.date(), (piece_end - current).total_seconds() / 60
        current = piece_end


# 泊まりの判定時刻（日本時間の午前3時）
JST = timezone(timedelta(hours=9))
NIGHT_CHECK_TIME = time(3, tzinfo=JST)


def count_nights(segments: list, start_date: date, end_date: date):
    """
    調布市に泊まった夜を数える（日付は夜の側。4/1の夜は4/2の午前3時で判定）

    午前3時の滞在記録があればその場所で判定し、
    なければ午前3時以前の最後の位置データ（滞在・移動の発着点・経路の点）で判定する。
    位置データが午前3時まで届いていない夜は数えない。

    戻り値: (滞在記録で判定した夜のリスト, 最後の位置で判定した夜のリスト)
    """
    visits = []  # (開始, 終了, 調布内か)
    points = []  # (時刻, 調布内か)

    def add_point(time_str, latlng_str):
        t = parse_timestamp(time_str)
        coords = parse_latlng(latlng_str)
        if t and coords:
            points.append((t, is_in_chofu(*coords)))

    for seg in segments:
        visit = seg.get("visit")
        if visit and visit.get("hierarchyLevel", 0) == 0:
            latlng_str = visit.get("topCandidate", {}).get("placeLocation", {}).get("latLng")
            coords = parse_latlng(latlng_str)
            start_time = parse_timestamp(seg.get("startTime"))
            end_time = parse_timestamp(seg.get("endTime"))
            if coords and start_time and end_time:
                visits.append((start_time, end_time, is_in_chofu(*coords)))
                add_point(seg["startTime"], latlng_str)
                add_point(seg["endTime"], latlng_str)

        activity = seg.get("activity")
        if activity:
            add_point(seg.get("startTime"), activity.get("start", {}).get("latLng"))
            add_point(seg.get("endTime"), activity.get("end", {}).get("latLng"))

        for point in seg.get("timelinePath", []):
            add_point(point.get("time"), point.get("point"))

    points.sort(key=lambda p: p[0])
    times = [p[0] for p in points]

    by_visit, by_last_point = [], []
    night = start_date
    while night <= end_date and times:
        check = datetime.combine(night + timedelta(days=1), NIGHT_CHECK_TIME)
        if check > times[-1]:
            break
        at_check = [inside for start, end, inside in visits if start <= check < end]
        if at_check:
            if any(at_check):
                by_visit.append(night)
        else:
            i = bisect_right(times, check)
            if i and points[i - 1][1]:
                by_last_point.append(night)
        night += timedelta(days=1)

    return by_visit, by_last_point


def analyze_timeline(json_path: str, start_date: date, end_date: date):
    """
    タイムラインデータを分析
    """
    print(f"Loading {json_path}...")
    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    
    segments = data.get("semanticSegments", [])
    print(f"Total segments: {len(segments)}")
    
    # 期間内の全日と調布滞在情報を記録
    all_days_in_range = set()  # 期間内の全アクティブ日
    chofu_days = defaultdict(float)  # 日付 -> 調布滞在時間（分）
    
    chofu_visits = []  # 調布訪問の詳細記録
    
    for seg in segments:
        start_time = parse_timestamp(seg.get("startTime"))
        end_time = parse_timestamp(seg.get("endTime"))
        
        if not start_time or not end_time:
            continue
        
        # 対象期間と重複しないデータはスキップ
        if end_time.date() < start_date or start_time.date() > end_date:
            continue
        
        # アクティブな日として記録
        day_minutes = [
            (day, minutes)
            for day, minutes in split_by_day(start_time, end_time)
            if start_date <= day <= end_date
        ]
        all_days_in_range.update(day for day, _ in day_minutes)
        
        # 訪問データがある場合（hierarchyLevel 0 のみカウントして重複を避ける）
        if "visit" in seg:
            visit = seg["visit"]
            # hierarchyLevel が 0 以外の場合はスキップ（ネストされた訪問は除外）
            hierarchy_level = visit.get("hierarchyLevel", 0)
            if hierarchy_level != 0:
                continue
            
            top_candidate = visit.get("topCandidate", {})
            place_location = top_candidate.get("placeLocation", {})
            latlng_str = place_location.get("latLng")
            
            if latlng_str:
                coords = parse_latlng(latlng_str)
                if coords and is_in_chofu(*coords):
                    # 日をまたぐ滞在は日ごとに分けてカウント（期間外は除く）
                    for day, minutes in day_minutes:
                        chofu_days[day] += minutes
                    duration_minutes = sum(minutes for _, minutes in day_minutes)
                    if not day_minutes:
                        continue
                    
                    chofu_visits.append({
                        "start": start_time,
                        "end": end_time,
                        "duration_minutes": duration_minutes,
                        "location": coords,
                        "semantic_type": top_candidate.get("semanticType", "UNKNOWN")
                    })
        
        # 経路データ(timelinePath)がある場合
        if "timelinePath" in seg:
            for point in seg["timelinePath"]:
                point_str = point.get("point")
                point_time = parse_timestamp(point.get("time"))
                if point_str and point_time and is_in_range(point_time, start_date, end_date):
                    coords = parse_latlng(point_str)
                    if coords and is_in_chofu(*coords):
                        all_days_in_range.add(point_time.date())
    
    # 結果の集計
    # 期間内の総日数を計算
    total_days_in_period = (end_date - start_date).days + 1
    total_active_days = len(all_days_in_range)
    days_with_chofu = len(chofu_days)
    total_chofu_minutes = sum(chofu_days.values())
    avg_stay_per_visit_day = total_chofu_minutes / days_with_chofu if days_with_chofu > 0 else 0
    
    # 連続日数を計算
    def calc_max_consecutive(dates_set):
        if not dates_set:
            return 0, None, None
        sorted_dates = sorted(dates_set)
        max_streak = 1
        current_streak = 1
        max_start = sorted_dates[0]
        max_end = sorted_dates[0]
        current_start = sorted_dates[0]
        
        for i in range(1, len(sorted_dates)):
            if (sorted_dates[i] - sorted_dates[i-1]).days == 1:
                current_streak += 1
            else:
                if current_streak > max_streak:
                    max_streak = current_streak
                    max_start = current_start
                    max_end = sorted_dates[i-1]
                current_streak = 1
                current_start = sorted_dates[i]
        
        # 最後のストリークをチェック
        if current_streak > max_streak:
            max_streak = current_streak
            max_start = current_start
            max_end = sorted_dates[-1]
        
        return max_streak, max_start, max_end
    
    max_consecutive, streak_start, streak_end = calc_max_consecutive(set(chofu_days.keys()))
    
    nights_by_visit, nights_by_last_point = count_nights(segments, start_date, end_date)
    nights = sorted(nights_by_visit + nights_by_last_point)
    
    # 結果表示
    print("\n" + "=" * 60)
    print(f"[RESULT] 調布市 タイムライン分析結果")
    print(f"  期間: {start_date} 〜 {end_date} ({total_days_in_period}日間)")
    print("=" * 60)
    
    print(f"\n[日数] 期間内のアクティブ日数: {total_active_days} 日")
    print(f"[調布] 調布市にいた日数: {days_with_chofu} 日")
    print(f"[割合] {days_with_chofu}/{total_days_in_period} ({100*days_with_chofu/total_days_in_period:.1f}%)" if total_days_in_period > 0 else "データなし")
    
    print(f"\n[時間] 調布市での総滞在時間: {total_chofu_minutes:.1f} 分 ({total_chofu_minutes/60:.1f} 時間)")
    print(f"[平均] 1日あたり平均滞在時間: {avg_stay_per_visit_day:.1f} 分 ({avg_stay_per_visit_day/60:.1f} 時間)")
    
    # 連続日数表示
    if max_consecutive > 0:
        print(f"\n[連続] 最大連続訪問日数: {max_consecutive} 日")
        print(f"       期間: {streak_start} 〜 {streak_end}")
    
    # 泊数
    print(f"\n[泊数] 調布市に泊まった回数: {len(nights)} 回")
    print(f"       午前3時の滞在記録で判定: {len(nights_by_visit)} 回 / 最後の位置で判定: {len(nights_by_last_point)} 回")
    for night in nights:
        mark = " (最後の位置で判定)" if night in nights_by_last_point else ""
        print(f"   {night}{mark}")
    
    # 訪問タイプ別の集計
    print("\n[訪問タイプ別集計]")
    type_counts = defaultdict(int)
    type_duration = defaultdict(float)
    for v in chofu_visits:
        stype = v["semantic_type"]
        type_counts[stype] += 1
        type_duration[stype] += v["duration_minutes"]
    
    for stype in sorted(type_counts.keys()):
        print(f"   - {stype}: {type_counts[stype]}回, 計{type_duration[stype]:.0f}分")
    
    # 月別集計
    print(f"\n[月別 調布市滞在日数]")
    monthly_days = defaultdict(set)
    for d in chofu_days.keys():
        monthly_days[(d.year, d.month)].add(d)
    
    # 期間内の全月を表示
    current = start_date.replace(day=1)
    while current <= end_date:
        year_month = (current.year, current.month)
        days_in_month = len(monthly_days.get(year_month, set()))
        bar = "#" * days_in_month
        print(f"   {current.year}/{current.month:2}月: {days_in_month:2}日 {bar}")
        # 次の月へ
        if current.month == 12:
            current = current.replace(year=current.year + 1, month=1)
        else:
            current = current.replace(month=current.month + 1)
    
    # 日別の詳細（上位10日）
    print(f"\n[滞在時間トップ10日]")
    sorted_days = sorted(chofu_days.items(), key=lambda x: x[1], reverse=True)[:10]
    for d, minutes in sorted_days:
        print(f"   {d}: {minutes:.0f}分 ({minutes/60:.1f}時間)")
    
    return {
        "total_days_in_period": total_days_in_period,
        "total_active_days": total_active_days,
        "days_with_chofu": days_with_chofu,
        "total_chofu_minutes": total_chofu_minutes,
        "avg_stay_per_day": avg_stay_per_visit_day,
        "daily_breakdown": dict(chofu_days),
        "visits": chofu_visits,
        "nights": nights
    }


if __name__ == "__main__":
    json_path = "Timeline.json"
    # 分析期間: 2025/04/01 〜 2026/01/17
    start_date = date(2025, 4, 1)
    end_date = date(2026, 1, 17)
    
    if len(sys.argv) > 1:
        json_path = sys.argv[1]
    if len(sys.argv) > 2:
        start_date = date.fromisoformat(sys.argv[2])
    if len(sys.argv) > 3:
        end_date = date.fromisoformat(sys.argv[3])
    
    results = analyze_timeline(json_path, start_date, end_date)

