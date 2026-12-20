import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from tobbyinbox.application_services import ApplicationServices, BrowserSession
from tobbyinbox.scripts import ScriptRegistry, ScriptError

PATH = 'personal-information/report.md'
ORIGIN = 'https://example.org'


def bind(state, grants, **options):
    app = dict(sdk_version=1, permissions=grants, dependencies={
        'report': dict(name='fetch', revision=1, origin=ORIGIN,
                       output_schema={'type': 'array', 'items': {'type': 'integer'}})
    })
    return ApplicationServices(state, ScriptRegistry(state / 'scripts.db'), app,
                               options.pop('caller', grants), **options)


def call(scope, method, **params):
    return asyncio.run(scope.services[method].invoke(params))


def test_local(tmp_path):
    grants = {'db.query': True, 'db.batch': True, 'library.read': [PATH],
              'library.write': [PATH, 'personal-information/MAINTENANCE.md']}
    scope = bind(tmp_path, grants)
    assert set(bind(tmp_path, grants, read_only=True).services) == {'db.query', 'library.read'}
    assert not bind(tmp_path, grants, caller={}).services
    call(scope, 'db.batch', sql='create table t(id integer primary key)', rows=[[]])
    insert = 'insert into t values (?)'
    with pytest.raises(ValueError):
        call(scope, 'db.batch', sql=insert, rows=[[1], [1]])
    call(scope, 'db.batch', sql=insert, rows=[[1]])
    with pytest.raises(ValueError):
        call(scope, 'db.query', sql='delete from t', bindings=[])
    with pytest.raises(ValueError):
        call(scope, 'library.write', path='personal-information/MAINTENANCE.md', text='bad')
    assert scope.writes == {'db.batch': 2}
    assert call(scope, 'db.query', sql='select * from t where id=?', bindings=[1])['rows'] == [[1]]
    for path in ('../report.md', 'personal-information/user-profile.md'):
        with pytest.raises(PermissionError):
            call(scope, 'library.write', path=path, text='bad')
    for text in ('first', 'second'):
        call(scope, 'library.write', path=PATH, text=text)
        assert call(scope, 'library.read', path=PATH).strip() == text
    assert 'report.md' in (tmp_path / 'library/personal-information/README.md').read_text()


class Page:
    url = ORIGIN
    document = 'doc'
    result = [1]

    async def call_tool(self, name, params):
        assert params['runtime_id'] == 'session'
        if name == 'page.info':
            data = dict(frames=[dict(frame_id='main', ready=True, url=self.url,
                                     document_id=self.document)])
        else:
            assert params['script'] == 'pinned'
            data = dict(value=self.result)
        return SimpleNamespace(is_error=False, structured_content=data)


def test_browser(tmp_path):
    registry = ScriptRegistry(tmp_path / 'scripts.db')
    for source in ('pinned', 'latest'):
        registry.save('fetch', ORIGIN, 'read', '', {'type': 'object'}, '', source)
    page = Page()
    session = BrowserSession(page, 'session', 'doc', frozenset([ORIGIN]), lambda *_: True)
    grants = {'browser.run': ['report']}
    params = dict(alias='report', args={})
    for target in (None, replace(session, authorize=None), replace(session, authorize=lambda *_: False),
                   replace(session, origins=frozenset([ORIGIN + ':444']))):
        with pytest.raises(PermissionError):
            call(bind(tmp_path, grants, browser=target), 'browser.run', **params)
    scope = bind(tmp_path, grants, browser=session)
    for fields in (dict(runtime_id='other'), dict(alias='fetch'), dict(args={'secret': 1}),
                   dict(script='arbitrary')):
        with pytest.raises(PermissionError):
            call(scope, 'browser.run', **(params | fields))
    assert call(scope, 'browser.run', **params) == [1]
    page.document = 'changed'
    with pytest.raises(ScriptError):
        call(scope, 'browser.run', **params)
    page.document = 'doc'
    page.url = ORIGIN + ':444'
    with pytest.raises(ScriptError):
        call(scope, 'browser.run', **params)
    page.url = ORIGIN
    page.result = ['wrong']
    from jsonschema import ValidationError
    with pytest.raises(ValidationError):
        call(scope, 'browser.run', **params)


def test_browser_write(tmp_path):
    ScriptRegistry(tmp_path / 'scripts.db').save(
        'fetch', ORIGIN, 'write', '', {'type': 'object'}, '', 'pinned')
    session = BrowserSession(Page(), 'session', 'doc', frozenset([ORIGIN]), lambda *_: True)
    grants = {'browser.run': ['report'], 'browser.send': ['report']}
    for options in (dict(read_only=True), dict(caller={'browser.run': ['report']})):
        with pytest.raises(PermissionError):
            call(bind(tmp_path, grants, browser=session, **options), 'browser.run',
                 alias='report', args={})
    scope = bind(tmp_path, grants, browser=session)
    assert call(scope, 'browser.run', alias='report', args={}) == [1]
    assert scope.writes == {'browser.run': 1}
