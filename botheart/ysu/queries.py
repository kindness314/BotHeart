"""The YSU command allowlist, with explicit projections of SDK models."""
from __future__ import annotations

import json
import logging
import re
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

from botheart.ysu import timetable
from botheart.ysu.cas_storage import read_cas_file, save_cas_file
from botheart.ysu.timetable import report, school_date, text
from botheart.ysu.go_catalog import parse_operation

if TYPE_CHECKING:
    from requests import Session
    from ysu_sdk.epay import EpayStatus
    from ysu_sdk.jwxt import JWXTClient, TermCalendar
    from ysu_sdk.ldxt import LdxtClient
    from ysu_sdk.meter import MeterClient
    from ysu_sdk.scxt import ScxtClient
    from ysu_sdk.xgxt import XGXTClient

_TERM = re.compile(r"(20[0-9]{2})-(20[0-9]{2})-([12])")
_CODE = re.compile(r"[A-Za-z0-9_.-]{1,40}")
_PAGE_NUMBER = re.compile(r"[1-9][0-9]{0,2}")
_SECTIONS = re.compile(r"([1-9][0-9]?)(?:-([1-9][0-9]?))?")
_PAGE = 16
_ROOM_PAGE = 6
_REQUEST_TIMEOUT = 6.0
log = logging.getLogger(__name__)

_INNOVATION_ACTIONS = frozenset({"innovation", "innovation-batches", "catalog"})
_ASSESSMENT_ACTIONS = frozenset({"assessment", "assessment-legacy"})
_ASSESSMENT_ROUTE = "xgxt.ysu.edu.cn/xsfw/sys/zhcptybbapp/*default/index.do"
_CAS_HOST = "cer.ysu.edu.cn"
_INNOVATION_HOST = "202.206.247.49"
LEGACY_ACTIONS = _INNOVATION_ACTIONS | {"assessment-legacy"}

_ACADEMIC = frozenset({"schedule", "lecture-snapshot", "exam-snapshot", "agenda-snapshot", "exams", "grades", "gpa", "plan",
                       "completion", "warnings", "campuses", "buildings", "classes", "class", "room",
                       "classrooms", "rooms"})
_METER = frozenset({"meter", "meter-recharges"})


class SetupRequired(Exception):
    """A required local setting or credential is missing or unusable."""


class NotConfiguredMeter(SetupRequired):
    """No meter account has been set by the operator."""


@dataclass(frozen=True)
class Query:
    action: str
    term: str | None = None
    period: str = ""
    page: int = 1
    code: str = ""
    keyword: str = ""
    day: date | None = None
    end: date | None = None
    sections: tuple[int, int] = (0, 0)
    options: tuple[str, ...] = ()


def _term(value: str) -> str:
    match = _TERM.fullmatch(value)
    if not match or int(match[2]) != int(match[1]) + 1:
        raise ValueError("invalid school term")
    return value


def _code(value: str) -> str:
    if not _CODE.fullmatch(value):
        raise ValueError("invalid lookup code")
    return value


def _page(value: str) -> int:
    if not _PAGE_NUMBER.fullmatch(value):
        raise ValueError("invalid page number")
    return int(value)


def _period(value: str, *, term_allowed: bool = False) -> str:
    if value in {"today", "tomorrow", "week", "next"} or (term_allowed and value == "term"):
        return value
    if timetable.numbered_week(value) is not None:
        return value
    school_date(value)
    return value


def _optional_term(words: list[str]) -> str | None:
    return _term(words.pop()) if words and _TERM.fullmatch(words[-1]) else None


def parse(args: str) -> Query:
    if len(args) > 180:
        raise ValueError("query arguments are too long")
    action, *words = args.split() or ["help"]
    if action == 'go':
        operation, options, page = parse_operation(words)
        return Query(action, code=operation, options=options, page=page)
    if action in {"help", "gpa", "completion", "warnings", "campuses", "labor", "labor-activities",
                  "innovation-batches", "ecard"} and not words:
        return Query(action)
    if action in {"schedule", "exams", "class", "room"}:
        term = _optional_term(words)
        code = _code(words.pop(0)) if action in {"class", "room"} and words else ""
        if len(words) > 1 or (action in {"class", "room"} and not code):
            raise ValueError("expected a timetable lookup")
        period = _period(words[0], term_allowed=action == "exams") if words else "term" if action == "exams" else "week"
        return Query(action, term=term, period=period, code=code)
    if action == "grades":
        term = _term(words.pop(0)) if words and _TERM.fullmatch(words[0]) else None
        if len(words) <= 1:
            return Query(action, term=term, page=_page(words[0]) if words else 1)
    if action in {"plan", "payments", "unpaid", "meter-recharges"} and len(words) <= 1:
        return Query(action, page=_page(words[0]) if words else 1)
    if action in {"buildings", "classes", "classrooms"} and len(words) <= 2:
        raw_code = words[0] if words else ""
        if action == "buildings" and raw_code == "-":
            code = ""
        else:
            code = _code(raw_code) if raw_code else ""
        if action == "classrooms" and not code:
            raise ValueError("expected teaching building code")
        if action == "classes" and code and not re.fullmatch(r"20[0-9]{2}", code):
            raise ValueError("expected year of entry")
        return Query(action, code=code, page=_page(words[1]) if len(words) == 2 else 1)
    if action == "rooms":
        term = _optional_term(words)
        if len(words) in (3, 4):
            code, raw_date, raw_sections, *pages = words
            match = _SECTIONS.fullmatch(raw_sections)
            if not match or not 1 <= int(match[1]) <= int(match[2] or match[1]) <= 30:
                raise ValueError("invalid school sections")
            return Query(action, term=term, code=_code(code), day=school_date(raw_date),
                         sections=(int(match[1]), int(match[2] or match[1])), page=_page(pages[0]) if pages else 1)
    if action in _ASSESSMENT_ACTIONS and len(words) <= 1:
        return Query(action, term=_term(words[0]) if words else None)
    if action == "innovation" and len(words) <= 1:
        return Query(action, code=_code(words[0]) if words else "")
    if action == "catalog" and words and words[0] in {"competitions", "activities"}:
        keyword = " ".join(words[2:])
        if len(keyword) <= 60:
            return Query(action, code=words[0], page=_page(words[1]) if len(words) >= 2 else 1, keyword=keyword)
    if action == "meter" and len(words) in (0, 2):
        if not words:
            return Query(action)
        first, last = map(school_date, words)
        if 0 <= (last - first).days <= 30:
            return Query(action, day=first, end=last)
    raise ValueError("unknown or invalid YSU query")


def _page_view(rows: list, page: int) -> list:
    first = (page - 1) * _PAGE
    return rows[first:first + _PAGE]


def _paged(title: str, page: int, lines: list[str], *, count: int | None = None) -> str:
    suffix = f"第 {page} 页" if count is None else f"第 {page}/{max(1, count)} 页"
    return report(f"{title} · {suffix}", lines, empty="本页暂无记录。")


def _cell(value: float | None, unit: str) -> str:
    return "暂无数据" if value is None else f"{value:.2f} {unit}"


def _academic(client: JWXTClient, query: Query) -> str:
    action = query.action
    if action == "grades":
        records = client.query_grades(term=query.term, page_number=query.page, page_size=_PAGE)
        return _paged(f"成绩 · {query.term or '全部学期'}", query.page, [
            f"{text(row.term)} {text(row.course_name)} · 成绩 {text(row.score or row.grade_level)} · "
            f"学分 {text(row.credit)} · 绩点 {text(row.grade_point)}"
            for row in records
        ])
    if action == "gpa":
        row = client.query_gpa_stats()
        return (f"教务学分与绩点\n必修学分 {text(row.required_credit_earned)}，选修学分 {text(row.elective_credit_earned)}，"
                f"学位课学分 {text(row.degree_credit_earned)}，未通过必修学分 {text(row.required_credit_failed)}\n"
                f"初次绩点 {text(row.gpa_initial)}，最高绩点 {text(row.gpa_highest)}，"
                f"学位课最高绩点 {text(row.degree_gpa_highest)}，加权均分 {text(row.weighted_avg)}")
    if action == "plan":
        records = client.query_training_plan(page_number=query.page, page_size=_PAGE)
        return _paged("个人培养方案", query.page, [
            f"{text(row.course_name)} · {'必修' if row.required else text(row.course_type)} · "
            f"{text(row.credit)} 学分 · 建议学期 {text(row.term)} · {text(row.course_group)}"
            for row in records
        ])
    if action == "completion":
        completion = client.query_academic_completion()
        groups = client.query_academic_completion_detail()
        title = (f"学业完成 · {'达标' if completion.passed else '未达标'}\n"
                 f"已完成 {text(completion.completed)} / 要求 {text(completion.total_required)} 学分，"
                 f"选修 {text(completion.elective)} 学分\n校方上次计算 {text(completion.last_calculated_at)}")
        return report(title, [
            f"{text(row.group_name)} · {text(row.completed_credits)} / {text(row.required_credits)} 学分"
            f" · {'达标' if row.passed else '未达标'}" for row in groups
        ])
    if action == "warnings":
        return report("学业预警", [
            f"{text(row.term)} {text(row.warning_type)} · 级别 {text(row.warning_level)} · "
            f"{text(row.start_date)} 至 {text(row.end_date)}" for row in client.query_academic_warnings()
        ])
    if action == "campuses":
        return report("校区", [f"{text(row.id)} {text(row.name)}" for row in client.query_campuses()])
    if action == "buildings":
        rows = client.query_teaching_buildings(campus=query.code or None)
        return _paged("教学楼", query.page, [f"{text(row.id)} {text(row.name)}" for row in _page_view(rows, query.page)],
                      count=(len(rows) + _PAGE - 1) // _PAGE)
    if action == "classes":
        rows = client.query_class_list(grade=query.code or None)
        return _paged("行政班", query.page, [
            f"{text(row.class_id)} {text(row.class_name)} · {text(row.department_display)}"
            for row in _page_view(rows, query.page)
        ], count=(len(rows) + _PAGE - 1) // _PAGE)
    if action == "classrooms":
        rows = client.query_classrooms(building=query.code, page_number=query.page, page_size=_PAGE)
        return _paged("教室", query.page, [
            f"{text(row.code)} {text(row.name)} · {text(row.building_display)} · {row.class_seats} 座"
            for row in rows
        ])
    return _academic_schedule(client, query)


def _academic_schedule(client: JWXTClient, query: Query) -> str:
    calendar = client.query_term_calendar(term=query.term)
    term = _term(calendar.term)
    if query.term is not None and term != query.term:
        raise ValueError("school returned a different term")
    action = query.action
    if action == "rooms":
        return _rooms(client, query, calendar, term)
    if action == "exam-snapshot":
        return json.dumps(timetable.exam_snapshot(client.query_exams(term=term)), ensure_ascii=False)
    if action == "exams" and query.period == "term":
        return timetable.exams_schedule(calendar, client.query_exams(term=term))
    week = timetable.numbered_week(query.period)
    if week is not None and week > calendar.total_weeks:
        return f"所选学期校历共 {calendar.total_weeks} 周。"
    first, last = timetable.date_range(query.period, timetable.today(), calendar)
    if action == "exams":
        return timetable.exams_schedule(calendar, client.query_exams(term=term), first, last)
    periods = client.query_class_periods()
    if action == "agenda-snapshot":
        return json.dumps(timetable.agenda_snapshot(
            calendar, periods, client.query_schedule(term=term),
            client.query_schedule_experimental(term=term, course_category="experiment"),
            client.query_exams(term=term),
        ), ensure_ascii=False)
    if action == "lecture-snapshot":
        return json.dumps(timetable.lecture_snapshot(calendar, periods, client.query_schedule(term=term)), ensure_ascii=False)
    if action == "schedule":
        return timetable.personal_schedule(
            calendar, periods, client.query_schedule(term=term),
            client.query_schedule_experimental(term=term, course_category="experiment"),
            client.query_exams(term=term), first, last,
        )
    if action == "class":
        rows = client.query_class_schedule(query.code, term=term)
        return timetable.campus_schedule(f"行政班 {query.code}", calendar, periods, rows, first, last)
    if action == "room":
        rows = client.query_classroom_schedule(query.code, term=term)
        return timetable.campus_schedule(f"教室 {query.code}", calendar, periods, rows, first, last)
    raise ValueError("unsupported academic timetable lookup")


def _rooms(client: JWXTClient, query: Query, calendar: TermCalendar, term: str) -> str:
    day = query.day
    if day is None:
        raise ValueError("expected a date for room availability")
    week = timetable.week_on(calendar, day)
    if week is None:
        return "日期不在所选学期校历范围内，无法判断教室排课。"
    first, last = query.sections
    periods = timetable.class_periods(client.query_class_periods())
    if not set(range(first, last + 1)) <= periods.keys():
        return "指定节次未列在校方作息表中。"
    rooms = client.query_classrooms(term=term, building=query.code, page_number=query.page, page_size=_ROOM_PAGE)
    candidates = []
    unknown = 0
    for room in rooms:
        if not room.code:
            unknown += 1
            continue
        status = timetable.room_status(client.query_classroom_schedule(room.code, term=term, week=week),
                                       week, day.isoweekday(), first, last)
        if status == "free":
            candidates.append(f"{text(room.name)} · {text(room.code)} · {room.class_seats} 座")
        elif status == "unknown":
            unknown += 1
    title = f"教学课表空档 · {day.isoformat()} 第 {week} 周 · 第 {first}–{last} 节 · 已查本页 {len(rooms)} 间教室"
    output = _paged(title, query.page, candidates)
    if unknown:
        output += f"\n另有 {unknown} 间教室的排课信息不完整。"
    return output + "\n请到现场确认，考试、活动及临时安排可能另占教室。"


def _assessment(client: XGXTClient, query: Query) -> str:
    year, term = (query.term[:4], query.term[-1]) if query.term else (None, None)
    row = client.query_evaluation_result(year, term)
    title = (f"综合测评 · {text(row.year_display or row.year)} {text(row.term_display or row.term)}\n"
             f"总分 {text(row.total_score)} · 班级名次 {text(row.class_rank or None)}/{text(row.class_size or None)}"
             f" · 年级名次 {text(row.grade_rank or None)}/{text(row.grade_size or None)}")
    return report(title, [f"{text(item.name)} · {text(item.score)} / {text(item.max_score)}" for item in row.indicators])


def _labor(client: LdxtClient, query: Query) -> str:
    if query.action == "labor-activities":
        return report("劳动活动", [
            f"{text(row.name)} · {text(row.location)} · {text(row.time_start)} 至 {text(row.time_end)}"
            f" · {_cell(row.hours, '小时')}" for row in client.query_enrollable_activities()
        ])
    summary = client.query_labor_summary()
    title = f"劳动教育 · 累计 {_cell(summary.total_hours, '小时')} · {_cell(summary.total_credits, '学分')}"
    return report(title, [
        f"{text(row.term)} {text(row.name)} · {_cell(row.hours, '小时')} · {text(row.status)}"
        for row in client.query_labor_records()
    ])


def _innovation(client: ScxtClient, query: Query) -> str:
    if query.action == "catalog":
        if query.code == "competitions":
            catalog = client.query_competitions(item_name=query.keyword, page_index=query.page)
            titles = [f"{text(row.name)} · {text(row.category_major)} · {text(row.status)}" for row in catalog.items]
            label = "创新竞赛库"
        else:
            catalog = client.query_activities(name=query.keyword, page_index=query.page)
            titles = [f"{text(row.name)} · {text(row.category)} · {text(row.organizer)}" for row in catalog.items]
            label = "创新活动库"
        return _paged(f"{label} · 共 {catalog.total_records} 条", catalog.page_index, titles, count=catalog.total_pages)
    if query.action == "innovation-batches":
        return report("双创认定批次", [f"{text(row.batch_id)} {text(row.name)}" for row in client.query_credit_batches()])
    summary = client.query_credit_summary()
    records = client.query_credit_records(batch_id=query.code)
    declarations = client.query_credit_declarations(batch_id=query.code)
    title = f"双创学分 · {_cell(summary.total_credits, '学分')} · 等级 {text(summary.grade)} · {query.code or '当前批次'}"
    return (report(title + "\n认定记录", [
        f"{text(row.item_name)} · {_cell(row.actual_score, '学分')} · {text(row.status)}" for row in records
    ], limit=12) + "\n" + report("申报记录", [
        f"{text(row.item_name)} · {_cell(row.score, '学分')} · {text(row.status)}" for row in declarations
    ], limit=12))


def payment_report(payments: EpayStatus, *, unpaid: bool, page: int = 1) -> str:
    records = payments.unpaid if unpaid else payments.records
    title = f"官方待缴 · {len(records)} 笔，共 {sum(row.amount_n for row in records):.2f} 元" if unpaid else f"缴费列表 · {len(records)} 笔"
    statuses = {"paid": "已缴", "unpaid": "未缴", "closed": "关闭", "expired": "过期", "unknown": "未知"}
    lines = []
    for row in _page_view(records, page):
        item = f"{text(row.pay_name)} · {row.amount_n:.2f} 元"
        if not unpaid:
            item += f" · {statuses.get(row.record_status, '未知')} · {text(row.over_time)}"
        lines.append(item)
    return _paged(title, page, lines, count=(len(records) + _PAGE - 1) // _PAGE)


def _meter(client: MeterClient, query: Query) -> str:
    room = client.query_room()
    if room is None:
        return "空调用电服务未返回已绑定的房间。"
    if query.action == "meter-recharges":
        rows = client.query_recharges(room.room_verify)
        if not rows:
            return "服务未返回空调充值记录。"
        return _paged("空调充值历史", query.page, [
            f"{text(row.time)} · {row.amount:.2f} kWh · {row.fare:.2f} 元" for row in _page_view(rows, query.page)
        ], count=(len(rows) + _PAGE - 1) // _PAGE)
    end = query.end or timetable.today()
    start = query.day or end - timedelta(days=29)
    overview = client.query_overview(room.room_verify)
    daily = client.query_daily_use(room.room_verify, start.isoformat(), end.isoformat())
    if overview is None or not overview.meters:
        header = "服务未返回电表概览。"
    else:
        header = report("空调用电概览", [
            f"{text(device.device_name)} · 剩余 {device.remaining:.2f} kWh · 今日 {device.today_use:.2f} kWh"
            f" · 单价 {device.price:.2f} 元/kWh" + (
                "\n月用量 " + "、".join(f"{text(month.month)} {month.use:.2f} kWh" for month in device.month_use[:6])
                if device.month_use else ""
            ) for device in overview.meters
        ], limit=4)
    if not daily:
        return f"{header}\n{start} 至 {end} · 服务未返回日用量。"
    return header + "\n" + report(f"{start} 至 {end} · 返回 {len(daily)} 天，共 {sum(row.use for row in daily):.2f} kWh", [
        f"{text(row.date)} · {row.use:.2f} kWh" for row in sorted(daily, key=lambda row: row.date)
    ], limit=31)


@contextmanager
def _cas_query(client_type, credential_file: str, session: Session):
    from ysu_sdk.cas import CASCredential

    if not credential_file:
        raise SetupRequired()
    path = Path(credential_file).expanduser()
    try:
        content = read_cas_file(path)
        credential = CASCredential.from_json(content.decode('utf-8'))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise SetupRequired() from exc
    if (any(cookie.domain != _CAS_HOST for cookie in credential.cookies)
            or not any(cookie.name == 'CASTGC' and cookie.value for cookie in credential.cookies)):
        raise SetupRequired()
    original = credential.to_json()
    client = client_type(credential=credential, session=session, timeout=_REQUEST_TIMEOUT)
    yield client
    updated = client.credential()
    if not any(cookie.domain == _CAS_HOST and cookie.name == 'CASTGC' and cookie.value
               for cookie in updated.cookies):
        return
    refreshed = updated.to_json()
    if refreshed != original:
        try:
            save_cas_file(path, refreshed, expected=content)
        except (OSError, ValueError) as exc:
            log.warning('Could not save rotated YSU CAS cookies (%s)', type(exc).__name__)


def _assessment_service_url(service: str, *, legacy: bool) -> str:
    if service != f"http://{_ASSESSMENT_ROUTE}":
        raise ValueError("unexpected YSU assessment CAS service")
    return service if legacy else f"https://{_ASSESSMENT_ROUTE}"


def _bounded(session: Session, deadline: float, *, https_hosts: tuple[str, ...], legacy: str = "") -> Session:
    from requests.adapters import HTTPAdapter
    from requests.exceptions import RequestException, Timeout

    class DeadlineAdapter(HTTPAdapter):
        def send(self, request, **kwargs):
            url = urlsplit(request.url)
            allowed = False
            if url.username is None and url.scheme == "https" and url.port in (None, 443):
                allowed = url.hostname in https_hosts
            elif url.username is None and url.scheme == "http" and url.port in (None, 80):
                path = unquote(url.path)
                if "\\" not in path and "%" not in path and not any(part in (".", "..") for part in path.split("/")):
                    if legacy == "innovation" and url.hostname == _INNOVATION_HOST:
                        allowed = path.startswith(("/ysu_pt/", "/ysu_xf/"))
                    elif legacy == "assessment":
                        allowed = f"{url.hostname}{path}" == _ASSESSMENT_ROUTE
            if not allowed:
                raise RequestException("YSU refused an unrecognized request origin or route")
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise Timeout("YSU query deadline reached")
            timeout = min(remaining, _REQUEST_TIMEOUT)
            kwargs["timeout"] = (timeout, timeout)
            return super().send(request, **kwargs)

    for prefix in ("https://", "http://"):
        session.adapters[prefix].close()
        session.mount(prefix, DeadlineAdapter())
    session.max_redirects = 10
    session.trust_env = False
    return session


def execute(query: Query, credential_file: str, meter_account: str, deadline: float) -> str:
    """Run one validated query. Network sessions and credentials stay on the worker."""
    from requests import Session

    action = query.action
    with ExitStack() as stack:
        hosts = ("xqh5.17wanxiao.com",) if action in _METER else (_CAS_HOST,)
        session = _bounded(stack.enter_context(Session()), deadline, https_hosts=hosts)
        if action in _METER:
            if not meter_account.strip():
                raise NotConfiguredMeter()
            from ysu_sdk.meter import MeterClient

            return _meter(MeterClient(meter_account.strip(), session=session, timeout=_REQUEST_TIMEOUT), query)

        from ysu_sdk.cas import CASClient

        if action in _ASSESSMENT_ACTIONS:
            from ysu_sdk.xgxt import XGXTClient

            legacy = action == "assessment-legacy"

            class AssessmentCAS(CASClient):
                def authorize(self, service_url, *, session=None):
                    return super().authorize(_assessment_service_url(service_url, legacy=legacy), session=session)

            cas = stack.enter_context(_cas_query(AssessmentCAS, credential_file, session))
            service = _bounded(stack.enter_context(Session()), deadline, https_hosts=(_CAS_HOST, "xgxt.ysu.edu.cn"),
                               legacy="assessment" if legacy else "")
            return _assessment(XGXTClient(cas, session=service, timeout=_REQUEST_TIMEOUT), query)

        cas = stack.enter_context(_cas_query(CASClient, credential_file, session))
        if action in {"labor", "labor-activities"}:
            from ysu_sdk.ldxt import LdxtClient

            labor = LdxtClient(cas)
            _bounded(stack.enter_context(labor.session), deadline, https_hosts=(_CAS_HOST, "ldxt.ysu.edu.cn"))
            return _labor(labor, query)
        if action in _INNOVATION_ACTIONS:
            from ysu_sdk.scxt import ScxtClient

            innovation = ScxtClient(cas)
            _bounded(stack.enter_context(innovation.session), deadline, https_hosts=(_CAS_HOST,), legacy="innovation")
            return _innovation(innovation, query)
        if action in _ACADEMIC:
            host = "jwxt.ysu.edu.cn"
        elif action == "ecard":
            host = "ehall.ysu.edu.cn"
        elif action in {"payments", "unpaid"}:
            host = "epay.ysu.edu.cn"
        else:
            raise ValueError("unsupported YSU query")
        service = _bounded(stack.enter_context(Session()), deadline, https_hosts=(_CAS_HOST, host))
        if action in _ACADEMIC:
            from ysu_sdk.jwxt import JWXTClient

            return _academic(JWXTClient(cas, session=service, timeout=_REQUEST_TIMEOUT), query)
        if action == "ecard":
            from ysu_sdk.ecard import EcardClient

            balance = EcardClient(cas, session=service, timeout=_REQUEST_TIMEOUT).query_balance()
            return (f"校园一卡通余额 {balance.balance:.2f} 元 · 状态 {text(balance.card_status_name)}"
                    if balance is not None else "一卡通服务未返回余额。")
        if action in {"payments", "unpaid"}:
            from ysu_sdk.epay import EpayClient

            payments = EpayClient(cas, session=service, timeout=_REQUEST_TIMEOUT).query_payments()
            return payment_report(payments, unpaid=action == "unpaid", page=query.page)
    raise ValueError("unsupported YSU query")
