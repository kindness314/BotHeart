import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from botheart.ysu import study
from botheart.ysu.queries import Query, _academic
from botheart.ysu.relay import create_app
from botheart.ysu.timetable import CAMPUS_TZ


class SchoolExams:
    def query_term_calendar(self, *, term):
        assert term is None
        return SimpleNamespace(term='2026-2027-1')

    def query_exams(self, *, term):
        assert term == '2026-2027-1'
        return [
            SimpleNamespace(name='高等数学', exam_date='', exam_time='2027-01-05 09:00–11:00',
                            exam_start_time='9:00', exam_end_time='11:00'),
            SimpleNamespace(name='线性代数', exam_date='', exam_time='待定',
                            exam_start_time='', exam_end_time=''),
            SimpleNamespace(name='大学物理', exam_date='2027-01-06', exam_time='',
                            exam_start_time='9:00:15', exam_end_time='11:00:30'),
        ]


@pytest.mark.asyncio
async def test_structured_exam_operation_uses_existing_relay_auth():
    async def execute(query):
        return _academic(SchoolExams(), query)

    token = 'test_token_only_for_study_regression'
    expected = {'version': 1, 'exams': [
        {'subject': '高等数学', 'day': '2027-01-05', 'start': '09:00', 'end': '11:00'},
        {'subject': '线性代数', 'day': None, 'start': None, 'end': None},
        {'subject': '大学物理', 'day': '2027-01-06', 'start': '09:00:15', 'end': '11:00:30'},
    ]}
    assert json.loads(_academic(SchoolExams(), Query('exam-snapshot'))) == expected
    async with TestClient(TestServer(create_app(token, execute))) as client:
        async with client.post('/query', data='exam-snapshot') as response:
            assert response.status == 401
        headers = {'Authorization': f'Bearer {token}'}
        async with client.post('/query', headers=headers, data='exam-snapshot unexpected') as response:
            assert response.status == 400
        async with client.post('/query', headers=headers, data='exam-snapshot') as response:
            assert response.status == 200
            assert json.loads(await response.text()) == expected


def test_exam_selection_asks_to_disambiguate_and_prefers_exact_subject():
    now = datetime(2026, 12, 1, tzinfo=CAMPUS_TZ)
    exams = [
        study.ExamSlot('高等数学（一）', '2027-01-08', '09:00', '11:00'),
        study.ExamSlot('高等数学（二）', '2027-01-09', '09:00', '11:00'),
        study.ExamSlot('高等数学（三）', '2026-11-30', '09:00', '11:00'),
    ]
    selected, clarification = study._choose_exam(exams, '高等数学', None, now)
    assert selected is None and '多场' in clarification
    assert study._choose_exam(exams, '高等数学', '2027-01-09', now)[0] == exams[1]
    assert study._choose_exam(exams, '高等数学(一)', None, now)[0] == exams[0]
    assert study._choose_exam(exams, '', None, now)[0] == exams[0]
