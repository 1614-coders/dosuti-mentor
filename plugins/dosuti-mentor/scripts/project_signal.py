"""Consent/preview-bound project instructions; macOS cooperative publication only."""
import hashlib,json,os,sys
from pathlib import Path
import project_mentor
if sys.platform=='darwin':
    import agents_storage as store
    PublishError=store.PublishError
else:
    store=None
    class PublishError(Exception):pass
BEGIN=b'<!-- DOSUTI-MENTOR:BEGIN v1 -->'
END=b'<!-- DOSUTI-MENTOR:END v1 -->'
BLOCK=BEGIN+b'\nDoSuti Mentor project policy: read the fresh local project mode before learning actions.\nUse the installed mentor-router skill by its stable name; never a version-specific cache path.\nprimary: route learning actions through the mentor. on-demand: explicit requests only.\noff/unconfigured: no learning reads or operations; ordinary work and smalltalk stay ordinary.\nIf the mentor is unavailable, report it; never claim restored context or a save.\nRespect higher-priority instructions and fresh revisions. No automatic course creation or grading.\n'+END+b'\n'


def require_platform():
    if store is None:raise RuntimeError('Safe project signal publication is macOS-only; no fallback')


def render(raw,remove=False):
    raw.decode('utf-8-sig')
    if len(raw)>32768:raise ValueError('AGENTS instruction budget exceeded')
    eol=b'\r\n' if b'\r\n' in raw else b'\n';block=BLOCK.replace(b'\n',eol)
    if raw.count(BEGIN)>1 or raw.count(END)>1:raise ValueError('Duplicate managed block')
    if BEGIN in raw or END in raw:
        if block not in raw:raise ValueError('Unknown or edited managed block; preserve instructions')
        return raw.replace(block,b'',1) if remove else raw
    if remove:return raw
    if raw and not raw.endswith(b'\n'):raise ValueError('Nonterminated AGENTS requires a revised explicit preview')
    result=raw+block
    if len(result)>32768:raise ValueError('AGENTS instruction budget exceeded')
    return result


def read_file(root):
    require_platform();fd=store.parent(root)
    try:
        try:os.stat('AGENTS.override.md',dir_fd=fd,follow_symlinks=False)
        except FileNotFoundError:pass
        else:raise ValueError('AGENTS.override.md shadows this file; separate consent required')
        try:source=store.leaf(fd,'AGENTS.md')
        except FileNotFoundError:return None,b''
        try:return store.snap(source),store.read(source)
        finally:os.close(source)
    finally:os.close(fd)


def inspect_file(root):return read_file(root)[0]


def preview(root,home):
    require_platform();root=Path(root)
    p=project_mentor.probe(root,workspace_root=root)
    if p['identity_status']!='valid' or p['binding_status']!='unchanged':raise ValueError('Confirm project policy/identity/bindings first')
    root=Path(p['root'])
    from managed_storage import safe,validate
    home=validate(safe(home))
    if home.is_relative_to(root):raise ValueError('Backups must be outside the project')
    old,raw=read_file(root);new=render(raw,remove=p['mode']=='off')
    return dict(schema='project_signal_preview_v1',root=str(root),home=str(home),
                policy={k:p[k] for k in ('project_id','directory','revision','settings_sha256','mode')},
                before=old,before_text=raw.decode('utf-8'),after_text=new.decode('utf-8'),
                after_sha256=hashlib.sha256(new).hexdigest(),cooperative_editing_required=True,
                limitation='Advisory lock cannot prevent an editor ignoring it from racing the final replace')


def backup_directory(home):
    fd=store.parent(home)
    try:
        try:os.mkdir('project-integration-backups',mode=0o700,dir_fd=fd)
        except FileExistsError:pass
        child=os.open('project-integration-backups',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)
        try:
            if os.fstat(child).st_uid!=os.getuid() or os.fstat(child).st_mode & 0o077 or store.metadata(child)['acl'] is not None:raise ValueError('Backup directory must be private and owned')
            os.fsync(child)
        finally:os.close(child)
        os.fsync(fd);store.fresh_parent(home,fd)
    finally:os.close(fd)
    return Path(home)/'project-integration-backups'


def apply(root,home,accepted,*,consent=False,cooperative=False,fault=lambda p:None,write_fn=os.write):
    if not consent or not cooperative:raise PermissionError('Explicit exact preview consent and cooperative editing agreement required')
    fresh=preview(root,home)
    if accepted!=fresh:raise ValueError('Project signal preview changed; obtain fresh consent')
    if fresh['before_text']==fresh['after_text']:return dict(state='unchanged',backup=None)
    backups=backup_directory(Path(fresh['home']));store.prepare(Path(fresh['root']))
    def checked(point):
        fault(point)
        if point=='before_cas':
            if preview(root,home)!=fresh:raise store.Conflict('Policy, override or AGENTS changed before publication')
    return store.publish(Path(fresh['root']),fresh['after_text'].encode('utf-8'),
             fresh['before']['sha256'] if fresh['before'] else None,expected_snapshot=fresh['before'],
             backup_root=backups,consent=True,cooperative=True,fault=checked,write_fn=write_fn)


def inspect_receipt(root,receipt):return store.inspect_receipt(root,receipt)


def restore(root,home,receipt,*,consent=False,cooperative=False):
    require_platform()
    from managed_storage import safe,validate
    home=validate(safe(home));backups=home/'project-integration-backups'
    if receipt.get('backup_root')!=str(backups):raise ValueError('Receipt does not belong to selected managed home')
    # Existing-file recovery only; absent original is handled by preview/removal
    # of the owned block, never by blindly deleting an AGENTS file.
    return store.restore(root,receipt,consent=consent,cooperative=cooperative)
