"""Public syntax and safe display fields for the pinned Go query backend."""
from dataclasses import dataclass
import re

from botheart.ysu.timetable import report, school_date, text


@dataclass(frozen=True)
class Operation:
    group: str
    title: str
    args: str
    fields: str
    examples: str = ''
    legacy: bool = False
    command_only: bool = False
    server_page: bool = False

    def example(self, key: str) -> str:
        return ' '.join(filter(None, (key, self.examples)))


operations = {
    'student': Operation('学业', '本人学籍', '', 'name department department_code major major_code class_name class_code grade_year campus student_status'),
    'grade-search': Operation('学业', '按课程名查询成绩', 'name term? page?', 'term course_name score_display credits grade_point', '物理', server_page=True),
    'gpa': Operation('学业', '学分与绩点', '', 'gpa total_credits earned_credits course_count failed_count'),
    'grade-statistics': Operation('学业', '班级成绩统计', 'term id id', 'scope max_score min_score avg_score total_count pass_rate', '2026-2027-1 CLASS COURSE'),
    'grade-distribution': Operation('学业', '班级成绩分布', 'term id id', 'scope level_name count percentage', '2026-2027-1 CLASS COURSE'),
    'grade-rank': Operation('学业', '本人成绩排名', 'term id id', 'scope rank total_count score', '2026-2027-1 CLASS COURSE'),
    'plan': Operation('学业', '培养方案课程', 'page?', 'KCM KCH XF KCXZDM_DISPLAY JYXQ XNXQDM'),
    'completion': Operation('学业', '学业完成情况', '', 'required_credits earned_credits remaining_credits completion_rate status last_calculated_at'),
    'completion-detail': Operation('学业', '学业完成明细', '', 'group_name category required_credits earned_credits description passed'),
    'warnings': Operation('学业', '学业预警', '', 'term level reason status'),
    'lectures': Operation('课表与考试', '理论课表', 'term? page?', '@courses'),
    'labs': Operation('课表与考试', '实验课表', 'term? page?', '@courses'),
    'unscheduled': Operation('课表与考试', '未排课程', 'term? page?', 'course_name course_code teacher weeks_text credits'),
    'periods': Operation('课表与考试', '节次时间', '', 'period name start_time end_time'),
    'calendar': Operation('课表与考试', '学期校历', 'term?', 'term start_date total_weeks'),
    'week': Operation('课表与考试', '教学周次', 'date', 'date term week week_day', '2026-12-07'),
    'courses-on-date': Operation('课表与考试', '指定日期课程', 'date', '@courses', '2026-12-07'),
    'makeup-batches': Operation('课表与考试', '补考批次', 'term?', 'batch_id batch_name term start_time end_time'),
    'makeup-courses': Operation('课表与考试', '补考科目', 'id registration', 'course_name course_code status_name can_signup', 'BATCH available'),
    'grade-years': Operation('场地与班级', '入学年级', '', 'code name'),
    'departments': Operation('场地与班级', '院系', 'page?', 'code name'),
    'majors': Operation('场地与班级', '专业', 'id page?', 'code name department_code', 'DEPT'),
    'classes': Operation('场地与班级', '班级', 'year id id page?', 'class_id class_name grade_year department_code major_code', '2026 DEPT MAJOR'),
    'class-schedule': Operation('场地与班级', '班级课表', 'id term? page?', '@courses', 'CLASS'),
    'campuses': Operation('场地与班级', '校区', '', 'code name'),
    'buildings': Operation('场地与班级', '教学楼', 'id? page?', 'code name'),
    'classrooms': Operation('场地与班级', '教室', 'id id term? page?', 'room_id room_name campus_code building_code capacity', 'CAMPUS BUILDING'),
    'room-schedule': Operation('场地与班级', '教室课表', 'id term? page?', '@courses', 'ROOM'),
    'evaluation-types': Operation('评教与签到', '评教类别', 'term?', 'code name pending_count'),
    'evaluation-pending': Operation('评教与签到', '待评教课程', 'id page?', 'task_id course_name teacher_name completed', 'TYPE'),
    'evaluation-detail': Operation('评教与签到', '评教题目', 'id page?', 'title type', 'TASK'),
    'mobile-lessons': Operation('评教与签到', '移动教务当前课程及活动', '', 'course_name activity_id title status sign_type'),
    'signin-detail': Operation('评教与签到', '签到活动详情', 'id', 'activity_id title signin_type start_time end_time', 'ACTIVITY'),
    'signin-status': Operation('评教与签到', '本人签到状态', 'id', 'sign_status sign_order signin_type sign_time', 'ACTIVITY'),
    'assessment-terms': Operation('综测', '综合测评学期', '', 'year term display is_default'),
    'assessment-result': Operation('综测', '综合测评成绩', 'year half', '@assessment', '2025 1'),
    'assessment-indicators': Operation('综测', '综合测评指标', 'year half', '@assessment', '2025 1'),
    'assessment-radar': Operation('综测', '综合测评雷达', 'year half', '@assessment', '2025 1'),
    'assessment-yearly': Operation('综测', '综测年度统计', '', '@assessment'),
    'report-years': Operation('综测', '学业报告年度', '', '@assessment'),
    'academic-report': Operation('综测', '学业成绩报告', 'year page?', '@assessment', '2025', server_page=True),
    'labor-records': Operation('劳动', '劳动记录', 'page?', 'term name category department time_start time_end hours status', server_page=True),
    'labor-summary': Operation('劳动', '劳动汇总', '', 'total_hours total_credits'),
    'labor-activities': Operation('劳动', '可报名劳动活动', 'page?', 'name category location time_start time_end hours enroll_start enroll_end is_enrolled'),
    'credit-declarations': Operation('双创与竞赛', '双创学分申报', 'page?', 'item_name category_major award_level reference_score actual_score year status', legacy=True, server_page=True),
    'credit-records': Operation('双创与竞赛', '双创学分认定', 'page?', 'item_name year category_major award_level actual_score grade batch status', legacy=True, server_page=True),
    'credit-summary': Operation('双创与竞赛', '双创学分汇总', '', 'grade total_credits', legacy=True),
    'competitions': Operation('双创与竞赛', '竞赛库', 'page?', 'code name category_major category_minor status', legacy=True, server_page=True),
    'activities': Operation('双创与竞赛', '活动库', 'page?', 'name organizer category detail', legacy=True, server_page=True),
    'competition-students': Operation('双创与竞赛', '竞赛系统学生查询', 'name page?', 'name college major', '张三', legacy=True, command_only=True, server_page=True),
    'competition-teachers': Operation('双创与竞赛', '竞赛系统教师查询', 'name page?', 'name college', '张三', legacy=True, command_only=True, server_page=True),
}

_COURSE_FIELDS = 'course_name course_code teacher location week_day start_period end_period weeks_text'
_ASSESSMENT_FIELDS = ('year term display name score value max_score total_score class_rank class_size grade_rank grade_size '
                      'course_name credits grade_point XN XQ XNXQDM XN_DISPLAY XQ_DISPLAY KCMC KCM XF CJ ZCJ XFJD '
                      'ZMC ZF ZDF ZBXMC ZBMC ZBZ DF XNXQ XNDM CPXN CPXQ ZHCPCJ ZCJPJZF BJPM NJPM BJRS NJRS '
                      'FS RK ZDZ ZBLB_DISPLAY FZFW BL GR AVG MAX ZYNJPM ZYNJRS XNZ XQZ XNXSZ XQXSZ KCXZDM CPXN_DISPLAY CPXQ_DISPLAY '
                      'label indicator indicatorName indicatorScore totalScore maxScore classRank gradeRank')
_ASSESSMENT_CONTAINERS = frozenset({'data', 'datas', 'rows', 'list', 'items', 'result', 'detail', 'children',
                                    'records', 'indicators', 'series', 'categories', 'values', 'scores', 'years',
                                    'ZBLIST', 'XNXX', 'getCpxnxq', 'tjsqhqxqzbxx', 'xycjbg'})
_LABELS = dict(zip(
    'name course_name course_code term score_display grade_point credits teacher location start_time end_time '
    'code title status category college major department year grade rank count page_index total_credits'.split(),
    '名称 课程 课程代码 学期 成绩 绩点 学分 教师 地点 开始 结束 代码 标题 状态 类别 学院 专业 院系 年度 等级 名次 人数 页码 总学分'.split(),
    strict=True,
))
_LABELS.update(ZBMC='指标', FS='得分', GR='个人得分', AVG='平均分', MAX='满分', ZDZ='满分',
               ZCJ='总分或成绩', BJPM='班级排名', ZYNJPM='专业年级排名', XNXSZ='学年', XQXSZ='学期',
               KCMC='课程', XF='学分', activity_id='活动编号', task_id='任务编号', batch_id='批次编号',
               total_hours='总学时', end_period='结束节次', start_period='开始节次')


def _parameter(kind: str, word: str) -> str:
    patterns = {'id': r'[A-Za-z0-9_.-]{1,40}', 'term': r'20[0-9]{2}-20[0-9]{2}-[12]',
                'page': r'[1-9][0-9]{0,2}', 'year': r'20[0-9]{2}', 'half': r'[12]',
                'registration': r'available|registered', 'date': r'20[0-9]{2}-[0-9]{2}-[0-9]{2}',
                'name': r'[A-Za-z\u3400-\u9fff][A-Za-z0-9\u3400-\u9fff·（）()-]{0,39}'}
    if not re.fullmatch(patterns[kind], word):
        raise ValueError(f'invalid {kind}')
    if kind == 'term' and int(word[5:9]) != int(word[:4]) + 1:
        raise ValueError('invalid term')
    if kind == 'date':
        school_date(word)
    return word


def parse_operation(words: list[str]) -> tuple[str, tuple[str, ...], int]:
    if not words or words[0] not in operations:
        raise ValueError('unknown Go query')
    action, *args = words
    spec = operations[action]
    if spec.command_only and (not args or len(args[0]) < 2):
        raise ValueError('provide a full name')
    result = []
    page = 1
    for token in spec.args.split():
        kind = token.removesuffix('?')
        if kind == 'page':
            if args:
                page = int(_parameter(kind, args.pop(0)))
            continue
        if token.endswith('?') and (not args or (kind == 'term' and '-' not in args[0])):
            result.append('')
            continue
        if not args:
            raise ValueError('missing query argument')
        result.append(_parameter(kind, args.pop(0)))
    if args:
        raise ValueError('too many query arguments')
    return action, tuple(result), page


def _assessment_rows(data, fields, depth=0):
    if depth >= 6:
        return
    if isinstance(data, dict):
        selected = {key: data[key] for key in fields if type(data.get(key)) in (str, int, float, bool)}
        if selected:
            yield selected
        for key in _ASSESSMENT_CONTAINERS:
            if key in data:
                yield from _assessment_rows(data[key], fields, depth + 1)
    elif isinstance(data, list):
        for row in data[:120]:
            yield from _assessment_rows(row, fields, depth + 1)


def render(query, data) -> str:
    spec = operations[query.code]
    fields = (_COURSE_FIELDS if spec.fields == '@courses' else
              _ASSESSMENT_FIELDS if spec.fields == '@assessment' else spec.fields).split()
    if data is None:
        rows = []
    elif spec.fields == '@assessment':
        rows = list(_assessment_rows(data, fields))
        if not rows and data and data not in ({'data': []}, {'data': None}):
            return f'{spec.title}\n校方响应暂无法识别。'
    elif isinstance(data, dict) and 'items' in data:
        rows = data['items']
    else:
        rows = data if isinstance(data, list) else [data]
    if not isinstance(rows, list):
        raise ValueError('invalid campus rows')
    size = 12 if spec.command_only else 16
    if not spec.server_page:
        rows = rows[(query.page - 1) * size:query.page * size]
    lines = []
    for row in rows[:size]:
        if not isinstance(row, dict):
            continue
        parts = [f'{_LABELS.get(key, key)} {text(row[key], 120)}' for key in fields
                 if type(row.get(key)) in (str, int, float, bool) and row[key] != '']
        if parts:
            lines.append(' · '.join(parts))
    if not lines and rows:
        return f'{spec.title}\n校方返回了记录，但可展示字段暂无法识别。'
    title = spec.title + (f' · 第 {query.page} 页' if 'page?' in spec.args else '')
    return report(title, lines, limit=size)
