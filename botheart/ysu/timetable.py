"""Project school week and section data into a campus-local timetable."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

if TYPE_CHECKING:
    from ysu_sdk.jwxt import ClassPeriod, Course, Exam, TermCalendar

try:
    CAMPUS_TZ = ZoneInfo("Asia/Shanghai")
except ZoneInfoNotFoundError:  # Windows installations can lack the IANA database.
    CAMPUS_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")

_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_NUMBERED_WEEK = re.compile(r"week:([1-9][0-9]?)")
_WEEK_RANGE = re.compile(r"([0-9]{1,2})(?:[-–~～至]([0-9]{1,2}))?周?(?:\(?([单双])周?\)?)?")
_CLOCK = re.compile(r"[0-9]{1,2}:[0-9]{2}(?::[0-9]{2})?")


def text(value: object, limit: int = 60) -> str:
    if value is None or value == "":
        return "—"
    if not isinstance(value, (str, float, int)):
        return "—"
    cleaned = " ".join("".join(char for char in str(value) if char.isprintable() or char.isspace()).split())
    return cleaned[:limit] + ("…" if len(cleaned) > limit else "") if cleaned else "—"


def report(title: str, rows: list[str], *, limit: int = 24, empty: str = "暂无记录。") -> str:
    if not rows:
        return f"{title}\n{empty}"
    lines = [title, *rows[:limit]]
    if len(rows) > limit:
        lines.append(f"仅显示前 {limit} 条，共 {len(rows)} 条。")
    return "\n".join(lines)


def school_date(value: str) -> date:
    if not _DATE.fullmatch(value):
        raise ValueError("expected a date in YYYY-MM-DD form")
    return date.fromisoformat(value)


def today() -> date:
    return datetime.now(CAMPUS_TZ).date()


def numbered_week(value: str) -> int | None:
    match = _NUMBERED_WEEK.fullmatch(value)
    return int(match[1]) if match and int(match[1]) <= 60 else None


def date_range(period: str, current: date, calendar: TermCalendar) -> tuple[date, date]:
    week = numbered_week(period)
    if week is not None:
        if week > calendar.total_weeks:
            raise ValueError("week is outside the school calendar")
        start = school_date(calendar.start_date)
        monday = start + timedelta(days=7 * (week - 1) - start.weekday())
        return monday, monday + timedelta(days=6)
    if period in ("week", "next"):
        monday = current - timedelta(days=current.weekday())
        if period == "next":
            monday += timedelta(days=7)
        return monday, monday + timedelta(days=6)
    if period == "today":
        return current, current
    if period == "tomorrow":
        tomorrow = current + timedelta(days=1)
        return tomorrow, tomorrow
    day = school_date(period)
    return day, day


def week_on(calendar: TermCalendar, day: date) -> int | None:
    first = school_date(calendar.start_date)
    if not 1 <= calendar.total_weeks <= 60:
        raise ValueError("invalid school calendar length")
    if day < first:
        return None
    week = ((day - first).days + first.weekday()) // 7 + 1
    return week if week <= calendar.total_weeks else None


def _week_active(course: Course, week: int) -> bool | None:
    bitmap = course.weeks_bitmap
    if bitmap and set(bitmap) <= {"0", "1"}:
        return week <= len(bitmap) and bitmap[week - 1] == "1"
    if not course.weeks:
        return None
    active = False
    weeks = re.sub(r"\s+", "", course.weeks).replace("（", "(").replace("）", ")")
    for item in re.split(r"[,，、;；]", weeks):
        match = _WEEK_RANGE.fullmatch(item)
        if match is None:
            return None
        first, last, parity = match.groups()
        start, end = int(first), int(last or first)
        if not 1 <= start <= end <= 60:
            return None
        if start <= week <= end and (parity is None or week % 2 == (parity == "单")):
            active = True
    return active


def _clock(value: str, *, keep_seconds: bool = False) -> str:
    if not _CLOCK.fullmatch(value):
        return ""
    hours, minutes, *seconds = map(int, value.split(":"))
    try:
        clock = time(hours, minutes, seconds[0] if seconds else 0)
        return clock.isoformat(timespec="seconds" if keep_seconds and clock.second else "minutes")
    except ValueError:
        return ""


def class_periods(periods: list[ClassPeriod]) -> dict[int, tuple[str, str]]:
    active = [period for period in periods if period.is_in_use] or periods
    return {period.section: (_clock(period.start_time), _clock(period.end_time)) for period in active}


def _sections(first: int, last: int) -> str:
    return f"第{first}节" if first == last else f"第{first}–{last}节"


@dataclass(frozen=True)
class _Meeting:
    day: date
    start: str
    end: str
    name: str
    location: str
    kind: str
    first_section: int = 0
    last_section: int = 0
    code: str = ""

    def line(self) -> str:
        fields = [self.day.isoformat()]
        if self.start and self.end:
            fields.append(f"{self.start}–{self.end}")
        if self.first_section:
            fields.append(_sections(self.first_section, self.last_section))
        elif not self.start or not self.end:
            fields.append("时段待定")
        fields.extend((self.kind, self.name, self.location))
        return " ".join(fields)


def _course_meetings(calendar: TermCalendar, periods: list[ClassPeriod],
                     lectures: list[Course], labs: list[Course],
                     first: date, last: date) -> tuple[list[_Meeting], bool]:
    times = class_periods(periods)
    meetings: dict[tuple, _Meeting] = {}
    uncertain = False
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        week = week_on(calendar, day)
        if week is None:
            continue
        for kind, courses in (("实验", labs), ("课程", lectures)):
            for course in courses:
                active = _week_active(course, week)
                if active is False:
                    continue
                if not 1 <= course.week_day <= 7:
                    uncertain = True
                    continue
                if course.week_day != day.isoweekday():
                    continue
                if active is None or not 1 <= course.start_section <= course.end_section:
                    uncertain = True
                    continue
                key = (day, course.start_section, course.end_section, course.code, course.name, course.classroom)
                if key in meetings:
                    continue
                start = times.get(course.start_section, ("", ""))[0]
                end = times.get(course.end_section, ("", ""))[1]
                meetings[key] = _Meeting(day, start, end, text(course.name), text(course.classroom),
                                         kind, course.start_section, course.end_section, str(course.code or ""))
    return list(meetings.values()), uncertain


def _exam_day(exam: Exam) -> date | None:
    raw = exam.exam_date or ""
    if not raw:
        match = _DATE.search(exam.exam_time or "")
        raw = match[0] if match else ""
    try:
        return school_date(raw)
    except ValueError:
        return None


def exam_snapshot(exams: list[Exam]) -> dict:
    rows = []
    for exam in exams:
        day = _exam_day(exam)
        subject = " ".join(str(exam.name or "").split())
        if subject:
            rows.append({"subject": subject, "day": day.isoformat() if day else None,
                         "start": _clock(exam.exam_start_time or "", keep_seconds=True) or None,
                         "end": _clock(exam.exam_end_time or "", keep_seconds=True) or None})
    return {"version": 1, "exams": rows}


def _exam_meetings(exams: list[Exam], first: date | None, last: date | None) -> tuple[list[_Meeting], bool]:
    meetings = []
    uncertain = False
    for exam in exams:
        day = _exam_day(exam)
        if day is None:
            uncertain = True
            continue
        if first is not None and last is not None and not first <= day <= last:
            continue
        start, end = _clock(exam.exam_start_time), _clock(exam.exam_end_time)
        meetings.append(_Meeting(day, start, end, text(exam.name), text(exam.exam_location), "考试"))
    return meetings, uncertain


def _meeting_rows(meetings: list[_Meeting]) -> list[str]:
    ordered = sorted(set(meetings), key=lambda m: (m.day, m.start or "99", m.first_section, m.last_section,
                                                   m.name, m.kind, m.location, m.end))
    return [meeting.line() for meeting in ordered]


def _window(calendar: TermCalendar, first: date, last: date) -> str:
    weeks = {week_on(calendar, first + timedelta(days=offset)) for offset in range((last - first).days + 1)}
    included = sorted(week for week in weeks if week is not None)
    label = "、".join(str(week) for week in included)
    week_label = f"第 {label} 周" if label else "不在该学期校历范围内"
    return f"{first.isoformat()} 至 {last.isoformat()} · {text(calendar.term)} · {week_label} · 北京时间"


def personal_schedule(calendar: TermCalendar, periods: list[ClassPeriod], lectures: list[Course],
                      labs: list[Course], exams: list[Exam], first: date, last: date) -> str:
    courses, unknown_courses = _course_meetings(calendar, periods, lectures, labs, first, last)
    exam_items, unknown_exams = _exam_meetings(exams, first, last)
    output = report(_window(calendar, first, last), _meeting_rows(courses + exam_items))
    if unknown_courses or unknown_exams:
        output += "\n另有时间未定或周次格式无法识别的校方记录。"
    return output


def lecture_snapshot(calendar: TermCalendar, periods: list[ClassPeriod], lectures: list[Course]) -> dict:
    first, _ = date_range("week", today(), calendar)
    _, last = date_range("next", today(), calendar)
    meetings, uncertain = _course_meetings(calendar, periods, lectures, [], first, last)
    if uncertain or any(not row.code or not row.start for row in meetings):
        raise ValueError("school schedule is incomplete")
    return {"term": calendar.term, "meetings": [
        {"code": row.code, "name": row.name, "week": week_on(calendar, row.day),
         "starts": datetime.combine(row.day, time.fromisoformat(row.start), CAMPUS_TZ).isoformat()}
        for row in meetings
    ]}


def agenda_snapshot(calendar: TermCalendar, periods: list[ClassPeriod], lectures: list[Course],
                    labs: list[Course], exams: list[Exam]) -> dict:
    first, _ = date_range('week', today(), calendar)
    last = date_range(f'week:{calendar.total_weeks}', today(), calendar)[1]
    meetings, uncertain = _course_meetings(calendar, periods, lectures, labs, first, last)
    if uncertain or any(not row.code or not row.start for row in meetings):
        raise ValueError('school schedule is incomplete')
    rows = [{'code': row.code, 'title': row.name, 'week': week_on(calendar, row.day),
             'starts_at': datetime.combine(row.day, time.fromisoformat(row.start), CAMPUS_TZ).isoformat(),
             'ends_at': datetime.combine(row.day, time.fromisoformat(row.end), CAMPUS_TZ).isoformat() if row.end else None,
             'start_section': row.first_section, 'end_section': row.last_section,
             'kind': 'lecture' if row.kind == '课程' else 'lab', 'location': row.location}
            for row in meetings]
    for exam in exams:
        day = _exam_day(exam)
        if day is not None and day < first:
            continue
        start = _clock(exam.exam_start_time or '', keep_seconds=True)
        end = _clock(getattr(exam, 'exam_end_time', '') or '', keep_seconds=True)
        rows.append({'title': text(exam.name), 'date': day.isoformat() if day else None,
                     'starts_at': datetime.combine(day, time.fromisoformat(start), CAMPUS_TZ).isoformat()
                     if day and start else None,
                     'ends_at': datetime.combine(day, time.fromisoformat(end), CAMPUS_TZ).isoformat()
                     if day and end else None, 'kind': 'exam', 'location': text(exam.exam_location)})
    sections = [{'number': number, 'start': start, 'end': end}
                for number, (start, end) in sorted(class_periods(periods).items()) if start and end and start < end]
    return {'version': 1, 'term': calendar.term, 'events': rows, 'periods': sections}


def exams_schedule(calendar: TermCalendar, exams: list[Exam],
                   first: date | None = None, last: date | None = None) -> str:
    title = _window(calendar, first, last) if first and last else f"{text(calendar.term)} 考试安排 · 北京时间"
    items, unknown = _exam_meetings(exams, first, last)
    output = report(title, _meeting_rows(items))
    if unknown:
        output += "\n另有考试日期未定，请查看教务系统。"
    return output


def campus_schedule(title: str, calendar: TermCalendar, periods: list[ClassPeriod],
                    courses: list[Course], first: date, last: date) -> str:
    meetings, unknown = _course_meetings(calendar, periods, courses, [], first, last)
    output = report(f"{title}\n{_window(calendar, first, last)}", _meeting_rows(meetings))
    if unknown:
        output += "\n另有时段未定或周次格式无法识别的排课记录。"
    return output


def room_status(courses: list[Course], week: int, weekday: int, first: int, last: int) -> str:
    """The caller queried this room and week. Missing section/weekday data is ambiguous."""
    uncertain = False
    for course in courses:
        if _week_active(course, week) is False:
            continue
        if not 1 <= course.week_day <= 7:
            uncertain = True
            continue
        if course.week_day != weekday:
            continue
        if not 1 <= course.start_section <= course.end_section:
            uncertain = True
            continue
        if course.start_section <= last and first <= course.end_section:
            return "occupied"
    return "unknown" if uncertain else "free"
