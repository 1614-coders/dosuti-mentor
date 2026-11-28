"""Manual, anonymous update checks; all remote responses are synthetic."""
import contextlib
import copy
import http.client
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import update_check as u


def release(tag='v1.0.3',**changes):
    return dict(tag_name=tag,draft=False,prerelease=False,published_at='2026-11-27T12:00:00Z',
                html_url='https://github.com/1614-coders/dosuti-mentor/releases/tag/'+tag,
                body='## Changes\n- Safer manual checks',**changes)


class UpdateCheck(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.manifest=self.root/'plugin.json'
        self.manifest.write_text(json.dumps(dict(name='dosuti-mentor',version='1.0.2')))

    def check(self,payload=None):
        with patch.object(u,'fetch_release',return_value=release() if payload is None else payload):
            return u.check(self.root)

    def test_available(self):
        result=self.check();self.assertEqual(result['status'],'update_available')
        self.assertTrue(result['update_available']);self.assertEqual(result['installed_version'],'1.0.2')
        self.assertEqual(result['latest_version'],'1.0.3');self.assertIn('1.0.3',result['message'])
        self.assertIn('Safer',result['release_notes'])

    def test_equal(self):
        self.assertEqual(self.check(release('v1.0.2'))['status'],'up_to_date')

    def test_develop_candidate_is_not_an_update_to_older_stable(self):
        result=self.check(release('v1.0.0'))
        self.assertEqual(result['status'],'installed_newer');self.assertFalse(result['update_available'])
        self.assertIn('1.0.0',result['message']);self.assertNotIn('актуальная стабильная',result['message'])

    def test_import_does_not_access_network(self):
        code="import socket; from unittest.mock import patch;\nwith patch.object(socket,'create_connection',side_effect=AssertionError('automatic network')):\n import update_check\n"
        p=subprocess.run([sys.executable,'-B','-c',code],env=dict(os.environ,PYTHONPATH=str(Path(u.__file__).parent)),capture_output=True,text=True,timeout=10)
        self.assertEqual(p.returncode,0,p.stderr)

    def test_actual_cli_offline_is_controlled_and_never_initializes_data(self):
        code="import socket,update_check; from unittest.mock import patch;\nwith patch.object(socket,'create_connection',side_effect=OSError('secret local path')):\n raise SystemExit(update_check.main([]))\n"
        before={p.name:p.read_bytes() for p in self.root.iterdir()}
        p=subprocess.run([sys.executable,'-B','-c',code],cwd=self.root,
            env=dict(os.environ,PYTHONPATH=str(Path(u.__file__).parent),DATA_ROOT=str(self.root/'must-not-exist'),GITHUB_TOKEN='secret-token'),
            capture_output=True,text=True,timeout=15)
        self.assertEqual(p.returncode,1,p.stderr);value=json.loads(p.stdout)
        self.assertEqual(value['status'],'check_failed');self.assertIsNone(value['update_available'])
        self.assertNotIn('secret',p.stdout+p.stderr)
        self.assertEqual(before,{p.name:p.read_bytes() for p in self.root.iterdir()})
        self.assertEqual(value['installed_version'],json.loads((Path(u.__file__).parents[1]/'plugin.json').read_text())['version'])

    def test_fallback_manifest_is_used_only_if_portable_missing(self):
        self.manifest.unlink();fallback=self.root/'.codex-plugin/plugin.json';fallback.parent.mkdir()
        fallback.write_text(json.dumps(dict(name='dosuti-mentor',version='2.0.0')))
        self.assertEqual(u.installed_version(self.root),'2.0.0')

    def test_disagreeing_manifests_fail_before_network(self):
        fallback=self.root/'.codex-plugin/plugin.json';fallback.parent.mkdir()
        fallback.write_text(json.dumps(dict(name='dosuti-mentor',version='1.0.0')))
        with patch.object(u,'fetch_release',side_effect=AssertionError('must not send')):
            result=u.check(self.root)
        self.assertEqual(result['reason'],'invalid_installation');self.assertIsNone(result['update_available'])

    def test_missing_manifests_do_not_fetch(self):
        self.manifest.unlink()
        with patch.object(u,'fetch_release',side_effect=AssertionError('must not send')):
            self.assertEqual(u.check(self.root)['reason'],'invalid_installation')

    def test_oversized_manifest_is_rejected(self):
        self.manifest.write_bytes(b' '* (u.MAX_MANIFEST+1))
        self.assertEqual(u.check(self.root)['reason'],'invalid_installation')

    def test_invalid_manifest_cannot_be_hidden_by_fallback(self):
        self.manifest.write_text('[]');fallback=self.root/'.codex-plugin/plugin.json';fallback.parent.mkdir()
        fallback.write_text(json.dumps(dict(name='dosuti-mentor',version='1.0.2')))
        self.assertEqual(u.check(self.root)['reason'],'invalid_installation')

    def test_notes_are_short_plain_untrusted_data(self):
        result=self.check(dict(release(),body='\x1b[31m## Changes\x1b[0m\n\u202e'+('x'*1000)))
        self.assertLessEqual(len(result['release_notes']),600)
        self.assertNotIn('\x1b',result['release_notes']);self.assertNotIn('\u202e',result['release_notes'])
        self.assertTrue(result['release_notes_untrusted'])

    def test_missing_release_notes_are_not_invented(self):
        for body in (None,'','\n\t'):
            with self.subTest(body=body):self.assertIsNone(self.check(dict(release(),body=body))['release_notes'])

    def test_matching_fallback_manifests(self):
        fallback=self.root/'.codex-plugin/plugin.json';fallback.parent.mkdir()
        fallback.write_bytes(self.manifest.read_bytes())
        self.assertEqual(u.installed_version(self.root),'1.0.2')

    def transport(self,raw=None,status=200,headers=None):
        raw=json.dumps(release()).encode() if raw is None else raw
        response=Mock();response.status=status
        fields={'Content-Type':'application/json','Content-Length':str(len(raw))}|(headers or {})
        response.getheader.side_effect=lambda key,default=None:fields.get(key,default)
        response.read1.side_effect=io.BytesIO(raw).read1
        connection=Mock();connection.getresponse.return_value=response
        return connection,response

    def test_transport_has_fixed_anonymous_request_and_verified_tls(self):
        connection,response=self.transport()
        with patch.dict(os.environ,GITHUB_TOKEN='token-sentinel',GH_TOKEN='gh-secret',HTTPS_PROXY='http://secret',DATA_ROOT=str(self.root)), \
             patch.object(u.http.client,'HTTPSConnection',return_value=connection) as constructor:
            result=u.check(self.root)
        self.assertEqual(result['status'],'update_available')
        self.assertEqual(constructor.call_count,1)
        self.assertEqual(constructor.call_args.args,('api.github.com',))
        context=constructor.call_args.kwargs['context']
        self.assertTrue(context.check_hostname);self.assertEqual(context.verify_mode,2)
        connection.request.assert_called_once_with('GET',u.ENDPOINT,headers=u.HEADERS)
        request=repr(connection.request.call_args)
        for secret in ('token-sentinel','gh-secret','Authorization',str(self.root),'1.0.2','course','progress'):
            self.assertNotIn(secret,request)
        self.assertNotIn('body',connection.request.call_args.kwargs)
        response.close.assert_called_once()
        connection.close.assert_called_once()

    def test_actual_network_boundary_preserves_all_user_sentinels(self):
        for name in ('course.json','progress.sqlite3','.dosuti-mentor.json'):(self.root/name).write_bytes(b'private-sentinel')
        before={p.name:p.read_bytes() for p in self.root.iterdir()}
        connection,_=self.transport()
        with patch.object(u.http.client,'HTTPSConnection',return_value=connection):self.assertTrue(u.check(self.root)['update_available'])
        self.assertEqual(before,{p.name:p.read_bytes() for p in self.root.iterdir()})
        self.assertNotIn('private-sentinel',repr(connection.request.call_args))

    def test_interrupted_response_closes_connection_and_does_not_claim_latest(self):
        connection,response=self.transport();response.read1.side_effect=http.client.IncompleteRead(b'partial')
        with patch.object(u.http.client,'HTTPSConnection',return_value=connection):value=u.check(self.root)
        self.assertEqual(value['reason'],'network_error');self.assertIsNone(value['latest_version'])
        self.assertIsNone(value['update_available']);connection.close.assert_called_once()

    def test_read_budget_expires_without_fictitious_completion(self):
        connection,response=self.transport()
        with patch.object(u.http.client,'HTTPSConnection',return_value=connection),patch.object(u.time,'monotonic',side_effect=[0,11]):
            value=u.check(self.root)
        self.assertEqual(value['reason'],'timeout');response.read1.assert_not_called();connection.close.assert_called_once()

    def test_unknown_length_is_bounded_and_supported(self):
        connection,_=self.transport(headers={'Content-Length':None})
        with patch.object(u.http.client,'HTTPSConnection',return_value=connection):self.assertEqual(u.check(self.root)['status'],'update_available')

    def test_oversized_unknown_length_stops_at_limit(self):
        connection,_=self.transport(raw=b' '*(u.MAX_RESPONSE+1),headers={'Content-Length':None})
        with patch.object(u.http.client,'HTTPSConnection',return_value=connection):self.assertEqual(u.check(self.root)['reason'],'invalid_response')
        connection.close.assert_called_once()

    def test_short_content_length_does_not_succeed(self):
        connection,_=self.transport(headers={'Content-Length':'9999'})
        with patch.object(u.http.client,'HTTPSConnection',return_value=connection):self.assertEqual(u.check(self.root)['reason'],'interrupted_response')

    def test_cli_rejects_install_url_token_and_version_overrides(self):
        for arguments in (['--install'],['--url','http://evil'],['--token','secret'],['--version','99.0.0']):
            with self.subTest(arguments=arguments),patch.object(u,'check',side_effect=AssertionError('should not execute')), \
                 contextlib.redirect_stderr(io.StringIO()),self.assertRaises(SystemExit) as caught:
                u.main(arguments)
            self.assertEqual(caught.exception.code,2)

    def test_cli_json_is_safe_with_ascii_only_stdout(self):
        code="import update_check; from unittest.mock import patch;\nwith patch.object(update_check,'fetch_release',side_effect=OSError('offline')):\n raise SystemExit(update_check.main([]))\n"
        process=subprocess.run([sys.executable,'-B','-c',code],capture_output=True,text=True,
            env=dict(os.environ,PYTHONPATH=str(Path(u.__file__).parent),PYTHONIOENCODING='ascii:strict'),timeout=10)
        self.assertEqual(process.returncode,1)
        self.assertEqual(process.stderr,'')
        self.assertEqual(json.loads(process.stdout)['status'],'check_failed')

    def test_manual_skill_and_package_contract(self):
        root=Path(u.__file__).parents[1];text=(root/'skills/check-updates/SKILL.md').read_text()
        for token in ('Проверь обновления DoSuti Mentor','update_check.py','Не устанавливай','Только по явному запросу','недоверенные'):
            self.assertIn(token,text)
        self.assertIn('name: check-updates',text)
        # Existing learning entry points must not automatically check versions.
        for path in root.joinpath('skills').glob('*/SKILL.md'):
            if path.parent.name!='check-updates':self.assertNotIn('update_check.py',path.read_text())


# Independent named cases: each verifies a distinct SemVer/boundary input.
def version_case(left,right,expected):
    def test(self):
        a,b=u.Version(left),u.Version(right)
        self.assertEqual((a>b)-(a<b),expected)
    return test

for index,(left,right,expected) in enumerate([
    ('1.0.2','1.0.10',-1),('1.9.0','1.10.0',-1),('9.0.0','10.0.0',-1),
    ('1.0.0','1.0.0',0),('1.0.0+local','1.0.0+remote',0),
    ('1.0.0-alpha','1.0.0-alpha.1',-1),('1.0.0-alpha.1','1.0.0-alpha.beta',-1),
    ('1.0.0-alpha.beta','1.0.0-beta',-1),('1.0.0-beta','1.0.0-beta.2',-1),
    ('1.0.0-beta.2','1.0.0-beta.11',-1),('1.0.0-beta.11','1.0.0-rc.1',-1),
    ('1.0.0-rc.1','1.0.0',-1),('1.0.1-alpha','1.0.0',1),
    ('1.0.0-2','1.0.0-10',-1),('1.0.0-a','1.0.0-9',1),
]):setattr(UpdateCheck,'test_semver_precedence_'+str(index),version_case(left,right,expected))


def invalid_version_case(value):
    def test(self):
        with self.assertRaises(ValueError):u.Version(value)
    return test
for index,value in enumerate(['1.0','v1.0.0','01.0.0','1.01.0','1.0.01','1.0.0-01','1.0.0-a..b',
    '1.0.0+',' 1.0.0','1.0.0\n','１.0.0','main',None,[],True,'1.0.0/'+'x'*140]):
    setattr(UpdateCheck,'test_invalid_version_'+str(index),invalid_version_case(value))


def invalid_release_case(changes):
    def test(self):
        value=self.check(dict(release(),**changes))
        self.assertEqual(value['reason'],'invalid_response');self.assertIsNone(value['update_available'])
    return test
for name,changes in dict(draft={'draft':True},prerelease={'prerelease':True},missing_flag={'draft':None},
    numeric_flag={'draft':0},missing_publication={'published_at':None},bad_date={'published_at':'yesterday'},
    naive_date={'published_at':'2026-11-27T00:00:00'},wrong_url={'html_url':'https://evil.invalid/'},
    wrong_repository={'html_url':'https://github.com/else/repo/releases/tag/v1.0.3'},
    notes_type={'body':[]},main_commit={'tag_name':'main'},pre_tag={'tag_name':'v1.0.3-rc.1'},
    no_tag={'tag_name':None}).items():
    setattr(UpdateCheck,'test_release_rejects_'+name,invalid_release_case(changes))


def transport_case(status=200,raw=None,headers=None,reason='invalid_response'):
    def test(self):
        conn,response=self.transport(status=status,raw=raw,headers=headers)
        with patch.object(u.http.client,'HTTPSConnection',return_value=conn):value=u.check(self.root)
        self.assertEqual(value['reason'],reason);self.assertIsNone(value['update_available']);conn.close.assert_called_once()
        conn.request.assert_called_once();response.close.assert_called_once()
    return test
for name,options in dict(redirect=dict(status=302,reason='http_error'),forbidden=dict(status=403,reason='http_error'),
    rate_limit=dict(status=429,reason='http_error'),server_failure=dict(status=500,reason='http_error'),
    no_release=dict(status=404,reason='no_stable_release'),html=dict(headers={'Content-Type':'text/html'}),
    compressed=dict(headers={'Content-Encoding':'gzip'}),oversized=dict(headers={'Content-Length':str(u.MAX_RESPONSE+1)}),
    negative_length=dict(headers={'Content-Length':'-1'}),huge_length=dict(headers={'Content-Length':'9'*100}),
    malformed=dict(raw=b'{'),wrong_utf8=dict(raw=b'\xff'),array=dict(raw=b'[]'),null=dict(raw=b'null'),
    scalar=dict(raw=b'42'),duplicate=dict(raw=b'{"draft":false,"draft":true}'),
    non_json_number=dict(raw=b'{"x":NaN}')).items():
    setattr(UpdateCheck,'test_transport_rejects_'+name,transport_case(**options))


def network_error_case(error,reason):
    def test(self):
        conn,_=self.transport();conn.request.side_effect=error
        with patch.object(u.http.client,'HTTPSConnection',return_value=conn):value=u.check(self.root)
        self.assertEqual(value['reason'],reason);self.assertIsNone(value['update_available']);conn.close.assert_called_once()
        self.assertNotIn('sensitive',json.dumps(value))
    return test
for name,error,reason in [('dns',socket.gaierror('sensitive'),'network_error'),
    ('timeout',TimeoutError('sensitive'),'timeout'),('disconnect',http.client.RemoteDisconnected('sensitive'),'network_error'),
    ('permission',PermissionError('sensitive'),'network_error')]:
    setattr(UpdateCheck,'test_network_'+name,network_error_case(error,reason))
