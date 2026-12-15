"""Identify and stop only the exact engine and descendants being managed."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from discovery import process_info
from platform_support.win32 import (
    win_descendants,
    win_process_csrf_token,
    win_process_ports,
    win_stop_process,
)

IS_WINDOWS = sys.platform == 'win32'


def process_environment(info,keys):
    """Read only selected fields, using the native user in restricted containers."""
    fields={key:info.get('env',{}).get(key) for key in keys if key in info.get('env',{})}
    if fields:return fields
    if IS_WINDOWS or not hasattr(os,'geteuid') or os.geteuid()!=0 or not info.get('uid'):return fields
    import pwd
    account=pwd.getpwuid(info['uid'])
    script="import json;from pathlib import Path;p=Path('/proc')/str("+str(info['pid'])+");s=(p/'stat').read_text().rsplit(')',1)[1].split();assert s[19]=="+repr(str(info['start_time']))+";e=dict(x.split('=',1) for x in (p/'environ').read_bytes().decode('utf-8',errors='replace').split('\\0') if '=' in x);print(json.dumps({k:e[k] for k in "+repr(tuple(keys))+" if k in e}))"
    try:
        result=subprocess.run([getattr(sys,'_base_executable',sys.executable),'-B','-c',script],
                              user=account.pw_uid,group=account.pw_gid,extra_groups=[],capture_output=True,text=True,timeout=3)
        if result.returncode==0:
            value=json.loads(result.stdout)
            if isinstance(value,dict):return {k:v for k,v in value.items() if k in keys and isinstance(v,str)}
    except (OSError,subprocess.TimeoutExpired,ValueError):pass
    return fields


class ExistingProcess:
    def __init__(self,info):self.pid=info['pid'];self.identity=info['start_time']
    def poll(self):
        value=process_info(self.pid)
        return None if value and value['start_time']==self.identity and value['state'] not in ('Z','zombie') else 0
    def wait(self,timeout=None):
        deadline=time.monotonic()+(timeout if timeout is not None else 60)
        while self.poll() is None:
            if time.monotonic()>=deadline:raise subprocess.TimeoutExpired('adopted Antigravity',timeout)
            time.sleep(.1)
        return 0


def descendants(pid):
    if IS_WINDOWS:
        return win_descendants(pid)
    all_processes={}
    for entry in Path('/proc').iterdir() if Path('/proc').is_dir() else []:
        if entry.name.isdigit():
            info=process_info(entry.name)
            if info:all_processes[info['pid']]=info
    result=[];parents={pid}
    while True:
        found=[p for p in all_processes.values() if p['ppid'] in parents and p['pid'] not in parents]
        if not found:break
        result.extend(found);parents.update(p['pid'] for p in found)
    return result


def stop_process(process,grace_period=6,config_dir=None):
    if IS_WINDOWS:
        win_stop_process(process, grace_period=grace_period, config_dir=config_dir)
        return
    if process is None or process.poll() is not None:return
    main=process_info(process.pid)
    if not main:return
    children=descendants(process.pid)
    def send(info,signal_number):
        current=process_info(info['pid'])
        if current and current['start_time']==info['start_time']:
            try:os.kill(info['pid'],signal_number)
            except ProcessLookupError:pass
    try:
        pgid=os.getpgid(process.pid)
    except ProcessLookupError:
        pgid=None
    if pgid==process.pid:
        try:os.killpg(process.pid,signal.SIGTERM)
        except ProcessLookupError:pass
    else:
        # Never kill a desktop session's shared process group.
        send(main,signal.SIGTERM)
    try:process.wait(timeout=grace_period)
    except subprocess.TimeoutExpired:
        send(main,signal.SIGKILL)
        try:process.wait(timeout=3)
        except subprocess.TimeoutExpired:pass
    for child in reversed(children):send(child,signal.SIGTERM)
    deadline=time.monotonic()+2
    while time.monotonic()<deadline:
        if not any((p:=process_info(child['pid'])) and p['start_time']==child['start_time'] and p['state']!='Z' for child in children):break
        time.sleep(.1)
    for child in reversed(children):send(child,signal.SIGKILL)


def process_ports(pid):
    if IS_WINDOWS:
        return win_process_ports(pid)
    identities=[pid]+[p['pid'] for p in descendants(pid)]
    inodes=set()
    for identifier in identities:
        folder=Path('/proc')/str(identifier)/'fd'
        try:
            for file in folder.iterdir():
                try:
                    link=os.readlink(file)
                    if link.startswith('socket:['):inodes.add(link[8:-1])
                except OSError:pass
        except OSError:pass
    if not inodes and hasattr(os,'geteuid') and os.geteuid()==0:
        info=process_info(pid)
        if info and info['uid']!=0:
            import pwd
            account=pwd.getpwuid(info['uid'])
            source="import os,json;from pathlib import Path; ids="+repr(identities)+"; result=[]\nfor pid in ids:\n try:\n  for file in (Path('/proc')/str(pid)/'fd').iterdir():\n   try:\n    link=os.readlink(file)\n    if link.startswith('socket:['):result.append(link[8:-1])\n   except OSError:pass\n except OSError:pass\nprint(json.dumps(result))"
            result=subprocess.run([getattr(sys,'_base_executable',sys.executable),'-B','-c',source],user=account.pw_uid,group=account.pw_gid,extra_groups=[],capture_output=True,text=True,timeout=5)
            if result.returncode==0:
                try:inodes.update(json.loads(result.stdout))
                except ValueError:pass
    ports=set()
    for file in [Path('/proc/net/tcp'),Path('/proc/net/tcp6')]:
        try:lines=file.read_text().splitlines()[1:]
        except OSError:continue
        for line in lines:
            parts=line.split()
            if len(parts)>9 and parts[3]=='0A' and parts[9] in inodes:
                ports.add(int(parts[1].split(':')[-1],16))
    return ports


def process_csrf_token(pid):
    """Read the language server's CSRF token from its process environment or argv."""
    candidates = descendants(pid)
    root_proc = process_info(pid)
    if root_proc:
        candidates.append(root_proc)
    candidates.sort(key=lambda item: 'language_server' not in Path(item['executable']).name.lower())
    for info in candidates:
        env = process_environment(info, ('ANTIGRAVITY_SERVER_CSRF_TOKEN',))
        token = env.get('ANTIGRAVITY_SERVER_CSRF_TOKEN')
        if token:
            return token
        args = info.get('args') or []
        for idx, arg in enumerate(args):
            if arg.startswith('--csrf_token=') and arg.split('=', 1)[1]:
                return arg.split('=', 1)[1]
            if arg == '--csrf_token' and idx + 1 < len(args) and args[idx + 1]:
                return args[idx + 1]
    return None
