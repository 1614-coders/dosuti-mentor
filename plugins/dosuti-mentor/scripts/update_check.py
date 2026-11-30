"""Explicit, read-only release check. No course/runtime/bootstrap imports or writes."""
import argparse
from datetime import datetime
from functools import total_ordering
import http.client
import json
import os
from pathlib import Path
import re
import socket
import ssl
import time
import unicodedata
from urllib.parse import quote

HOST = 'api.github.com'
ENDPOINT = '/repos/1614-coders/dosuti-mentor/releases/latest'
RELEASE_PREFIX = 'https://github.com/1614-coders/dosuti-mentor/releases/tag/'
HEADERS = {'Accept':'application/vnd.github+json', 'User-Agent':'DoSuti-Mentor-update-check',
           'X-GitHub-Api-Version':'2026-03-10'}
TIMEOUT = 5.0  # Socket inactivity bound; name resolution remains OS-controlled.
READ_BUDGET = 10.0
MAX_RESPONSE = 1024 * 1024
MAX_MANIFEST = 64 * 1024
SEMVER = re.compile(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)'
                    r'(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?'
                    r'(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?')


class CheckError(ValueError):
    """A public reason code, never raw server/OS exceptions or local paths."""


@total_ordering
class Version:
    """SemVer 2 precedence; build metadata never changes version precedence."""
    def __init__(self,value):
        if not isinstance(value,str) or len(value)>128:
            raise ValueError('Invalid version')
        match=SEMVER.fullmatch(value)
        if match is None:raise ValueError('Invalid version')
        self.core=tuple(int(n) for n in match.group(1,2,3))
        self.pre=tuple(match[4].split('.')) if match[4] else ()
        if any(n.isdigit() and len(n)>1 and n.startswith('0') for n in self.pre):
            raise ValueError('Invalid prerelease identifier')

    def __eq__(self,other):
        if not isinstance(other,Version):return NotImplemented
        return self.core==other.core and self.pre==other.pre

    def __lt__(self,other):
        if not isinstance(other,Version):return NotImplemented
        if self.core!=other.core:return self.core<other.core
        if not self.pre or not other.pre:return bool(self.pre) and not other.pre
        for left,right in zip(self.pre,other.pre):
            if left==right:continue
            if left.isdigit() and right.isdigit():return int(left)<int(right)
            if left.isdigit()!=right.isdigit():return left.isdigit()
            return left<right
        return len(self.pre)<len(other.pre)


def unique_object(pairs):
    result={}
    for key,value in pairs:
        if key in result:raise ValueError('Duplicate JSON key')
        result[key]=value
    return result


def invalid_constant(value):
    raise ValueError('Non-JSON number')


def decode(raw):
    return json.loads(raw.decode('utf-8'),object_pairs_hook=unique_object,parse_constant=invalid_constant)


def installed_version(root=None):
    """Inspect the executing installation, never cwd, env versions or remote main."""
    root=Path(root) if root is not None else Path(__file__).resolve().parents[1]
    versions=[]
    for path in (root/'plugin.json',root/'.codex-plugin/plugin.json'):
        try:
            with path.open('rb') as stream:raw=stream.read(MAX_MANIFEST+1)
        except FileNotFoundError:continue
        if len(raw)>MAX_MANIFEST:raise ValueError('Manifest too large')
        value=decode(raw)
        if not isinstance(value,dict) or value.get('name')!='dosuti-mentor':
            raise ValueError('Invalid plugin manifest')
        version=value.get('version');Version(version);versions.append(version)
    if not versions or len(set(versions))!=1:raise ValueError('Missing or inconsistent manifests')
    return versions[0]


def ssl_context():
    """Preserve default/explicit trust; supplement only an unconfigured store.

    A capath can load certificates lazily: a zero CA count alone is not proof
    that system trust is absent. Never change trust after a failed handshake.
    """
    context=ssl.create_default_context()
    if 'SSL_CERT_FILE' in os.environ or 'SSL_CERT_DIR' in os.environ:
        return context
    paths=ssl.get_default_verify_paths()
    if any(context.cert_store_stats().values()) or paths.cafile or paths.capath:
        return context
    try:
        import certifi
        context.load_verify_locations(cafile=certifi.where())
    except (ImportError,OSError,ValueError,TypeError) as error:
        raise CheckError('ca_unavailable') from error
    if not context.cert_store_stats()['x509_ca']:
        raise CheckError('ca_unavailable')
    return context


def fetch_release():
    """One fixed anonymous HTTPS request, no proxies/auth/redirect/retry/cache."""
    connection=http.client.HTTPSConnection(HOST,timeout=TIMEOUT,context=ssl_context())
    response=None
    try:
        connection.request('GET',ENDPOINT,headers=dict(HEADERS))
        response=connection.getresponse()
        if response.status!=200:
            raise CheckError('no_stable_release' if response.status==404 else 'http_error')
        content_type=response.getheader('Content-Type','').split(';',1)[0].strip().lower()
        if content_type not in ('application/json','application/vnd.github+json'):
            raise CheckError('invalid_response')
        encoding=response.getheader('Content-Encoding','identity').lower()
        if encoding!='identity':raise CheckError('invalid_response')
        length=response.getheader('Content-Length')
        if length is not None and (not re.fullmatch(r'[0-9]+',length) or len(length)>10 or int(length)>MAX_RESPONSE):
            raise CheckError('invalid_response')
        deadline=time.monotonic()+READ_BUDGET;chunks=[];size=0
        while True:
            remaining=deadline-time.monotonic()
            if remaining<=0:raise TimeoutError('Read budget exhausted')
            if connection.sock is not None:connection.sock.settimeout(min(TIMEOUT,remaining))
            chunk=response.read1(min(64*1024,MAX_RESPONSE+1-size))
            if not chunk:break
            size+=len(chunk)
            if size>MAX_RESPONSE:raise CheckError('invalid_response')
            chunks.append(chunk)
        if length is not None and size!=int(length):raise CheckError('interrupted_response')
        return decode(b''.join(chunks))
    finally:
        try:
            if response is not None:response.close()
        finally:
            connection.close()


def latest_release(value):
    if not isinstance(value,dict) or value.get('draft') is not False or value.get('prerelease') is not False:
        raise ValueError('Not a stable release')
    tag=value.get('tag_name')
    if not isinstance(tag,str):raise ValueError('Invalid release tag')
    version=tag[1:] if tag.startswith('v') else tag
    parsed=Version(version)
    if parsed.pre:raise ValueError('Prerelease tag is not stable')
    published=value.get('published_at')
    if not isinstance(published,str) or len(published)>64:raise ValueError('Unpublished release')
    date=datetime.fromisoformat(published.replace('Z','+00:00'))
    if date.tzinfo is None:raise ValueError('Missing publication timezone')
    url=RELEASE_PREFIX+quote(tag,safe='')
    if value.get('html_url') not in (url,RELEASE_PREFIX+tag):raise ValueError('Unexpected release URL')
    body=value.get('body')
    if body is not None and not isinstance(body,str):raise ValueError('Invalid release notes')
    body=re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]','',body or '')
    body=''.join(c for c in body if c in '\n\t' or not unicodedata.category(c).startswith('C'))
    notes=' '.join(re.sub(r'^\s*[#*>-]+\s*','',line).strip() for line in body.splitlines() if line.strip())
    if len(notes)>600:notes=notes[:597]+'...'
    return dict(version=version,url=url,notes=notes or None)


def check(root=None):
    result=dict(status='check_failed',installed_version=None,latest_version=None,
                update_available=None,message='Не удалось проверить обновления. Попробуй позже.',
                release_url=None,release_notes=None,release_notes_untrusted=True)
    try:result['installed_version']=installed_version(root)
    except (OSError,ValueError,RecursionError):
        return dict(result,reason='invalid_installation',message='Не удалось определить установленную версию DoSuti Mentor.')
    try:release=latest_release(fetch_release())
    except CheckError as error:return dict(result,reason=str(error))
    except (TimeoutError,socket.timeout):return dict(result,reason='timeout')
    except (OSError,http.client.HTTPException):return dict(result,reason='network_error')
    except (ValueError,RecursionError):return dict(result,reason='invalid_response')
    installed=Version(result['installed_version']);latest=Version(release['version'])
    if installed<latest:
        status='update_available';message=f"Установлена версия {result['installed_version']}. Доступна {release['version']}."
    elif installed==latest:
        status='up_to_date';message=f"У тебя актуальная стабильная версия DoSuti Mentor ({result['installed_version']})."
    else:
        status='installed_newer';message=f"Установлена версия {result['installed_version']}, она новее стабильного релиза {release['version']}. Обновления нет."
    return dict(result,status=status,message=message,latest_version=release['version'],update_available=installed<latest,
                release_url=release['url'],release_notes=release['notes'])


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)  # Deliberately no token, URL, course, install or version overrides.
    result=check();print(json.dumps(result,ensure_ascii=True))  # JSON remains portable on non-UTF-8 consoles.
    return 1 if result['status']=='check_failed' else 0


if __name__=='__main__':
    raise SystemExit(main())
