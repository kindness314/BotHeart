import json
import sys
from types import ModuleType

import pytest

from botheart.ysu import queries
from botheart.ysu.queries import Query
from scripts.ysu_login import _save


@pytest.mark.parametrize('outcome, expected', [
    ('rotated', 'rotated'),
    ('unchanged', 'original'),
    ('failed', 'original'),
    ('relogin', 'manual-login'),
])
def test_successful_cas_query_persists_only_the_current_rotation(tmp_path, monkeypatch, outcome, expected):
    class Credential:
        def __init__(self, value):
            self.value = value
            self.cookies = [type('Cookie', (), {'domain': 'cer.ysu.edu.cn', 'name': 'CASTGC', 'value': value})()]

        def to_json(self):
            return json.dumps({'ticket': self.value})

        @classmethod
        def from_json(cls, text):
            return cls(json.loads(text)['ticket'])

    class CASClient:
        def __init__(self, credential, **kwargs):
            self.current = credential

        def credential(self):
            return self.current

    path = tmp_path / 'cas.json'
    _save(path, Credential('original').to_json())

    def academic(cas, query):
        if outcome != 'unchanged':
            cas.current = Credential('rotated')
        if outcome == 'failed':
            raise ValueError('query rejected')
        if outcome == 'relogin':
            _save(path, Credential('manual-login').to_json())
        return 'query result'

    cas = ModuleType('ysu_sdk.cas')
    cas.CASCredential = Credential
    cas.CASClient = CASClient
    jwxt = ModuleType('ysu_sdk.jwxt')
    jwxt.JWXTClient = lambda cas, **kwargs: cas
    monkeypatch.setitem(sys.modules, 'ysu_sdk.cas', cas)
    monkeypatch.setitem(sys.modules, 'ysu_sdk.jwxt', jwxt)
    monkeypatch.setattr(queries, '_academic', academic)

    if outcome == 'failed':
        with pytest.raises(ValueError, match='query rejected'):
            queries.execute(Query('exam-snapshot'), str(path), '', 1e20)
    else:
        assert queries.execute(Query('exam-snapshot'), str(path), '', 1e20) == 'query result'
    assert json.loads(path.read_text()) == {'ticket': expected}


@pytest.mark.parametrize('kind, message, needs_login', [
    ('NotAuthenticatedError', 'CAS returned to its login page', True),
    ('NotLoggedInError', 'session expired, redirected to CAS login page', True),
    ('NotLoggedInError', 'HTTP 403 from service', False),
    ('ConnectionError', 'upstream unavailable', False),
])
def test_ysu_asks_for_login_only_on_explicit_cas_rejection(monkeypatch, kind, message, needs_login):
    from botheart.ysu import worker

    def rejected(*args):
        raise type(kind, (Exception,), {})(message)

    monkeypatch.setattr(worker, 'execute', rejected)
    result = worker._execute_one(Query('exam-snapshot'), 'unused', '', 1e20)
    assert ('CAS 授权失败' in result) is needs_login
