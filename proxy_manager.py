import os
import json
import uuid
import time
import subprocess
import urllib.request
import ipaddress
import urllib.parse
import copy
from config import atomic_json

class ProxyManager:
    def __init__(self, data_dir):
        self.file_path = os.path.join(data_dir, "proxies.json")
        self.proxies = self._load()

    def _load(self):
        if os.path.exists(self.file_path):
            try:
                with open(self.file_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                raise ValueError('代理配置文件损坏，请从备份恢复') from e
        return []

    def _save(self):
        atomic_json(self.file_path, self.proxies)

    def list_proxies(self):
        return self.proxies

    def get_proxy(self, proxy_id):
        for p in self.proxies:
            if p["id"] == proxy_id:
                return p
        return None

    @staticmethod
    def normalize_protocol(protocol):
        if not isinstance(protocol,str):raise ValueError('协议必须是字符串')
        value=protocol.lower().strip()
        return {'ss5':'socks5','socks':'socks5','socks5h':'socks5'}.get(value,value)

    @staticmethod
    def public_proxy(item, reveal_password=False):
        if not item: raise ValueError('代理节点不存在')
        result={k:v for k,v in item.items() if k!='password'}
        result['protocol']=ProxyManager.normalize_protocol(item.get('protocol','http'))
        result['has_password']=bool(item.get('password'))
        if reveal_password: result['password']=item.get('password','')
        return result

    @staticmethod
    def validate_fields(name, protocol, host, port, username='', password='', *, allow_legacy=False):
        if not all(isinstance(value,str) for value in (name,protocol,host,username,password)):
            raise ValueError('节点文本字段必须是字符串')
        protocol=ProxyManager.normalize_protocol(protocol)
        host=host.strip().strip('[]')
        if protocol not in ('http','https','socks5') and not (allow_legacy and protocol in ('socks4','socks4a')):
            raise ValueError('仅支持 HTTP、HTTPS 和 SOCKS5；其他节点请先转换为 HTTP 或 SOCKS5 端口')
        try:
            if isinstance(port,bool) or isinstance(port,float):raise ValueError()
            port=int(port)
        except (ValueError,TypeError):raise ValueError('端口必须是 1–65535 的整数')
        if not name.strip() or not host or any(c in host for c in '/@?# \\') or any(ord(c)<32 or ord(c)==127 for c in host) or not 1<=port<=65535:
            raise ValueError('请填写有效的代理名称、主机和端口')
        if ':' in host:
            try:ipaddress.IPv6Address(host)
            except ValueError:raise ValueError('IPv6 地址格式无效')
        return dict(name=name.strip(),protocol=protocol,host=host,port=port,username=username.strip(),password=password)

    def add_proxy(self, name, protocol, host, port, username="", password=""):
        fields=self.validate_fields(name,protocol,host,port,username,password)
        p_id=uuid.uuid4().hex
        while self.get_proxy(p_id):p_id=uuid.uuid4().hex
        stamp=time.strftime('%Y-%m-%d %H:%M:%S')
        item=dict(id=p_id,created_at=stamp,updated_at=stamp,**fields)
        self.proxies.append(item)
        try:self._save()
        except Exception:
            self.proxies.remove(item)
            raise
        return item

    @staticmethod
    def parse_link(row, fallback_name='导入节点', *, allow_legacy=False):
        if not isinstance(row,str) or not row.strip() or len(row.splitlines())!=1:
            raise ValueError('编辑节点时只能填写一个链接')
        parsed=urllib.parse.urlsplit(row.strip() if '://' in row else 'http://'+row.strip())
        protocol=ProxyManager.normalize_protocol(parsed.scheme)
        if protocol not in ('http','https','socks5') and not (allow_legacy and protocol in ('socks4','socks4a')):
            raise ValueError('节点链接仅支持 HTTP、HTTPS 和 SOCKS5')
        if parsed.path not in ('','/') or parsed.query or not parsed.hostname:
            raise ValueError('节点链接无效')
        port=parsed.port or (443 if parsed.scheme=='https' else 8080 if parsed.scheme=='http' else 1080)
        return ProxyManager.validate_fields(urllib.parse.unquote(parsed.fragment) or fallback_name,
            protocol,parsed.hostname,port,urllib.parse.unquote(parsed.username or ''),urllib.parse.unquote(parsed.password or ''),allow_legacy=allow_legacy)

    def prepare_update(self, proxy_id, fields):
        item=self.get_proxy(proxy_id)
        if not item:raise ValueError('代理节点不存在')
        allowed={'name','protocol','host','port','username','password','clear_password','link'}
        if set(fields)-allowed:raise ValueError('节点 ID 和创建时间不可修改')
        candidate=copy.deepcopy(item)
        legacy=item.get('protocol') in ('socks4','socks4a')
        link=fields.get('link','')
        if link:
            linked=self.parse_link(link,fields.get('name',item['name']),allow_legacy=legacy)
            if 'name' in fields and link.strip()==self.get_proxy_link(item):
                # A node label is metadata. Keep the old connection URI and update
                # its untouched remark, while still checking every connection field.
                linked['name']=fields['name']
            self.check_link_consistency(linked,fields,item)
            candidate.update(linked)
        else:
            for key in ('name','protocol','host','port','username'):
                if key in fields:candidate[key]=fields[key]
            if fields.get('clear_password') is True:candidate['password']=''
            elif fields.get('password') not in (None,''):candidate['password']=fields['password']
        keep_legacy=legacy and candidate.get('protocol')==item.get('protocol')
        candidate.update(self.validate_fields(**{key:candidate.get(key,'') for key in ('name','protocol','host','port','username','password')},allow_legacy=keep_legacy))
        return candidate

    @staticmethod
    def check_link_consistency(linked, fields, existing=None):
        manual=copy.deepcopy(linked)
        checked=[]
        for key in ('name','protocol','host','port','username'):
            if key in fields:manual[key]=fields[key];checked.append(key)
        if 'password' in fields or fields.get('clear_password') is True:
            if fields.get('clear_password') is True:manual['password']=''
            elif existing is not None and fields.get('password') in (None,''):
                manual['password']=existing.get('password','')
            else:manual['password']=fields.get('password','')
            checked.append('password')
        keep_legacy=existing is not None and manual.get('protocol')==existing.get('protocol') and existing.get('protocol') in ('socks4','socks4a')
        normalized=ProxyManager.validate_fields(**manual,allow_legacy=keep_legacy)
        def comparable(key,value):
            if key=='host':
                try:return ipaddress.ip_address(value).compressed
                except ValueError:return value.lower()
            return value
        labels=dict(name='节点名称',protocol='协议',host='地址',port='端口',username='用户名',password='密码')
        conflicts=[labels[key] for key in checked if comparable(key,normalized[key])!=comparable(key,linked[key])]
        if conflicts:raise ValueError('保存失败：节点链接与下方字段不一致（'+ '、'.join(conflicts)+'）。请点击中间上下箭头同步转换，或清空链接后只用下方字段。')

    def add_from_input(self, fields):
        allowed={'name','protocol','host','port','username','password','link'}
        if set(fields)-allowed:raise ValueError('创建节点不能指定 ID 或创建时间')
        if fields.get('link'):
            linked=self.parse_link(fields['link'],fields.get('name') or '导入节点')
            self.check_link_consistency(linked,fields)
            return self.add_proxy(**linked)
        return self.add_proxy(fields.get('name',''),fields.get('protocol','http'),fields.get('host',''),fields.get('port',0),fields.get('username',''),fields.get('password',''))

    def import_proxy(self, value):
        """Keep an unused portable ID; never overwrite a different existing node."""
        import re
        if not isinstance(value,dict):raise ValueError('代理文件格式无效')
        fields=self.validate_fields(**{key:value.get(key,'') for key in ('name','protocol','host','port','username','password')})
        portable_id=value.get('id')
        if not isinstance(portable_id,str) or not re.fullmatch(r'[a-f0-9]{8,32}',portable_id):portable_id=None
        existing=self.get_proxy(portable_id) if portable_id else None
        if existing and all((self.normalize_protocol(existing.get(key,'')) if key=='protocol' else existing.get(key,''))==fields[key] for key in fields):return existing
        identifier=portable_id if portable_id and not existing else uuid.uuid4().hex
        while self.get_proxy(identifier):identifier=uuid.uuid4().hex
        stamp=time.strftime('%Y-%m-%d %H:%M:%S')
        item=dict(id=identifier,created_at=stamp,updated_at=stamp,**fields)
        self.proxies.append(item)
        try:self._save()
        except Exception:
            self.proxies.remove(item);raise
        return item

    def update_proxy(self, proxy_id, fields):
        candidate=self.prepare_update(proxy_id,fields)
        item=self.get_proxy(proxy_id)
        original=copy.deepcopy(item)
        candidate['updated_at']=time.strftime('%Y-%m-%d %H:%M:%S')
        item.clear();item.update(candidate)
        try:self._save()
        except Exception:
            item.clear();item.update(original)
            raise
        return item

    def delete_proxy(self, proxy_id):
        self.proxies = [p for p in self.proxies if p["id"] != proxy_id]
        self._save()
        return True
    def import_links(self, text):
        rows=[line.strip() for line in text.splitlines() if line.strip()]
        if not rows or len(rows)>100: raise ValueError('请填写 1–100 个节点链接，每行一个')
        parsed_nodes=[]
        for index,row in enumerate(rows,1):
            try:parsed_nodes.append(self.parse_link(row,'导入节点-%d'%index))
            except ValueError as e:raise ValueError('第 %d 行：%s'%(index,e))
        original=list(self.proxies)
        try:return [self.add_proxy(**node) for node in parsed_nodes]
        except Exception:
            self.proxies=original;self._save();raise

    def get_proxy_url(self, p, *, remote_dns=True):
        if not p:
            return None
        proto = self.normalize_protocol(p.get("protocol", "http"))
        if proto=='socks5' and remote_dns:proto='socks5h'
        auth = ""
        if p.get("username"):
            pwd = p.get("password", "")
            auth = urllib.parse.quote(p['username'], safe='') + ':' + urllib.parse.quote(pwd, safe='') + '@'
        host = p['host']
        if ':' in host: host = '[' + host + ']'
        return f"{proto}://{auth}{host}:{p['port']}"

    def get_proxy_link(self, p):
        """Reconstruct an importable link from the node's current saved fields."""
        if not p:raise ValueError('代理节点不存在')
        return self.get_proxy_url(p,remote_dns=False)+'#'+urllib.parse.quote(p.get('name',''),safe='')

    def test_proxy(self, p_or_id):
        if isinstance(p_or_id, str):
            p = self.get_proxy(p_or_id)
        else:
            p = p_or_id
        if not p:
            return {"ok": False, "error": "代理未找到"}

        proxy_url = self.get_proxy_url(p)
        start_t = time.time()
        run_kwargs = dict(stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=8)
        if os.name == 'nt' and hasattr(subprocess, 'CREATE_NO_WINDOW'):
            run_kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW
        try:
            # Pass authenticated proxy URLs via curl stdin config (-K -) so passwords never appear in argv /proc/cmdline.
            if p.get("password"):
                escaped = proxy_url.replace("\\", "\\\\").replace('"', '\\"')
                cmd = ["curl", "-fsS", "-m", "7", "--noproxy", "", "-K", "-", "https://api.ipify.org?format=json"]
                res = subprocess.run(cmd, input=f'proxy = "{escaped}"\n', **run_kwargs)
            else:
                cmd = [
                    "curl", "-fsS", "-m", "7", "--noproxy", "",
                    "--proxy", proxy_url,
                    "https://api.ipify.org?format=json"
                ]
                res = subprocess.run(cmd, **run_kwargs)
            latency = int((time.time() - start_t) * 1000)
            if res.returncode == 0 and res.stdout:
                data = json.loads(res.stdout)
                return {
                    "ok": True,
                    "ip": data.get("ip", "未知IP"),
                    "latency_ms": latency
                }
            else:
                err = res.stderr.strip() or "连接超时或无响应"
                return {"ok": False, "error": err, "latency_ms": latency}
        except FileNotFoundError:
            return self._test_proxy_python(proxy_url, start_t)
        except Exception as e:
            return {"ok": False, "error": str(e), "latency_ms": 0}

    @staticmethod
    def _test_proxy_python(proxy_url, start_t):
        import asyncio
        import aiohttp
        from outbound_proxy import OutboundProxy

        async def probe():
            async with OutboundProxy(proxy_url) as bridge, aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=7), trust_env=False
            ) as client:
                async with client.get("https://api.ipify.org?format=json", proxy=bridge.url) as response:
                    if response.status != 200:
                        return {"ok": False, "error": f"HTTP {response.status}", "latency_ms": int((time.time() - start_t) * 1000)}
                    data = await response.json()
                    return {"ok": True, "ip": data.get("ip", "未知IP"), "latency_ms": int((time.time() - start_t) * 1000)}

        try:
            return asyncio.run(probe())
        except Exception as e:
            return {"ok": False, "error": str(e), "latency_ms": int((time.time() - start_t) * 1000)}
