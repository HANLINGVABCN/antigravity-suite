"""Proxy pool persistence, multi-protocol validation, chained proxy resolution, and health testing."""
from __future__ import annotations

import copy
import ipaddress
import json
import os
import re
import subprocess
import time
import urllib.parse
import uuid
from typing import Any, Dict, List, Optional, Tuple

from config import atomic_json
from proxy_protocols import (
    LEGACY_PROTOCOLS,
    SECRET_CONFIG_KEYS,
    build_link,
    build_singbox_outbounds,
    chain_signature,
    is_singbox_protocol,
    normalize_protocol as _normalize_protocol,
    parse_link as _parse_link,
    public_node,
    split_import_lines,
    validate_node_fields,
)

MAX_CHAIN_DEPTH = 4


class ProxyManager:
    def __init__(self, data_dir, config=None):
        self.data_dir = str(data_dir)
        self.config = config if isinstance(config, dict) else None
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
        if not proxy_id:
            return None
        for p in self.proxies:
            if p["id"] == proxy_id:
                return p
        return None

    @staticmethod
    def normalize_protocol(protocol):
        return _normalize_protocol(protocol)

    @staticmethod
    def public_proxy(item, reveal_password=False):
        return public_node(item, reveal_password=reveal_password)

    def describe_proxy(self, item, reveal_password=False):
        """Return public proxy dict enriched with upstream jump name and chain labels."""
        pub = self.public_proxy(item, reveal_password=reveal_password)
        upstream_id = str(item.get('upstream_proxy_id') or '').strip()
        if upstream_id:
            up = self.get_proxy(upstream_id)
            pub['upstream_proxy_id'] = upstream_id
            pub['upstream_proxy_name'] = up['name'] if up else '（已失效跳板）'
            try:
                chain = self.resolve_chain(item)
                pub['chain_names'] = [hop['name'] for hop in chain]
            except ValueError:
                pub['chain_names'] = [pub['upstream_proxy_name'], item['name']]
        return pub

    @staticmethod
    def validate_fields(
        name,
        protocol,
        host,
        port,
        username='',
        password='',
        config=None,
        upstream_proxy_id='',
        *,
        allow_legacy=False,
    ):
        return validate_node_fields(
            name,
            protocol,
            host,
            port,
            username,
            password,
            config=config,
            upstream_proxy_id=upstream_proxy_id,
            allow_legacy=allow_legacy,
        )

    def dependent_proxies(self, proxy_id):
        if not proxy_id:
            return []
        return [p for p in self.proxies if str(p.get('upstream_proxy_id') or '').strip() == proxy_id]

    def chain_contains(self, leaf_proxy_id, target_proxy_id):
        if not leaf_proxy_id or not target_proxy_id:
            return False
        current_id = leaf_proxy_id
        seen = set()
        while current_id:
            if current_id == target_proxy_id:
                return True
            if current_id in seen:
                return False
            seen.add(current_id)
            node = self.get_proxy(current_id)
            if not node:
                return False
            current_id = str(node.get('upstream_proxy_id') or '').strip()
        return False

    def _max_descendant_depth(self, proxy_id, seen=None):
        if not proxy_id:
            return 0
        if seen is None:
            seen = {proxy_id}
        best = 0
        for child in self.dependent_proxies(proxy_id):
            cid = child['id']
            if cid in seen:
                continue
            depth = 1 + self._max_descendant_depth(cid, seen | {cid})
            if depth > best:
                best = depth
        return best

    def validate_chain_assignment(self, proxy_id, upstream_proxy_id):
        if upstream_proxy_id is None:
            return ''
        if not isinstance(upstream_proxy_id, str):
            raise ValueError('前置跳板代理 ID 必须是字符串')
        upstream_id = upstream_proxy_id.strip()
        if not upstream_id:
            return ''
        if proxy_id and upstream_id == proxy_id:
            raise ValueError('不能将节点自身设为前置跳板代理')
        upstream = self.get_proxy(upstream_id)
        if not upstream:
            raise ValueError('所选前置跳板代理不存在')
        # Detect cycle and ancestor depth
        ancestors = []
        cursor = upstream
        seen = set()
        while cursor is not None:
            cid = cursor['id']
            if proxy_id and cid == proxy_id:
                raise ValueError('不能形成链式代理循环引用')
            if cid in seen:
                raise ValueError('所选前置跳板已存在循环引用')
            seen.add(cid)
            ancestors.append(cursor)
            next_id = str(cursor.get('upstream_proxy_id') or '').strip()
            if not next_id:
                break
            cursor = self.get_proxy(next_id)
            if cursor is None:
                raise ValueError('所选前置跳板的上游节点不存在')
        desc_depth = self._max_descendant_depth(proxy_id) if proxy_id else 0
        if len(ancestors) + 1 + desc_depth > MAX_CHAIN_DEPTH:
            raise ValueError(f'链式代理总跳数不能超过 {MAX_CHAIN_DEPTH} 跳')
        return upstream_id

    def resolve_chain(self, proxy_or_id):
        node = self.get_proxy(proxy_or_id) if isinstance(proxy_or_id, str) else proxy_or_id
        if not node:
            raise ValueError('代理节点不存在')
        reversed_chain = []
        seen = set()
        cursor = node
        while cursor is not None:
            cid = cursor.get('id')
            if cid:
                if cid in seen:
                    raise ValueError('检测到链式代理循环引用，请检查跳板配置')
                seen.add(cid)
            reversed_chain.append(cursor)
            if len(reversed_chain) > MAX_CHAIN_DEPTH:
                raise ValueError(f'链式代理最多支持 {MAX_CHAIN_DEPTH} 跳')
            up_id = str(cursor.get('upstream_proxy_id') or '').strip()
            if not up_id:
                break
            cursor = self.get_proxy(up_id)
            if cursor is None:
                raise ValueError('链式代理中引用的前置跳板节点不存在')
        reversed_chain.reverse()
        return reversed_chain

    def resolve_target(self, proxy_or_id, *, config=None):
        if not proxy_or_id:
            return None
        chain = self.resolve_chain(proxy_or_id)
        landing = chain[-1]
        requires_sb = len(chain) > 1 or is_singbox_protocol(landing.get('protocol', 'http'))
        sig = chain_signature(chain)
        if not requires_sb:
            return {
                'url': self.get_proxy_url(landing, remote_dns=True),
                'chain': copy.deepcopy(chain),
                'singbox_outbounds': [],
                'landing_tag': None,
                'requires_singbox': False,
                'signature': sig,
                'data_dir': self.data_dir,
            }
        outbounds, landing_tag = build_singbox_outbounds(chain)
        return {
            'url': None,
            'chain': copy.deepcopy(chain),
            'singbox_outbounds': outbounds,
            'landing_tag': landing_tag,
            'requires_singbox': True,
            'signature': sig,
            'data_dir': self.data_dir,
        }

    def export_node_payload(self, proxy_or_id):
        """Return node dict suitable for profile/proxy.json, embedding upstream_chain when chained."""
        chain = self.resolve_chain(proxy_or_id)
        leaf = copy.deepcopy(chain[-1])
        if len(chain) > 1:
            leaf['upstream_chain'] = [copy.deepcopy(hop) for hop in chain[:-1]]
        return leaf

    def add_proxy(self, name, protocol, host, port, username="", password="", config=None, upstream_proxy_id=""):
        clean_upstream = self.validate_chain_assignment(None, upstream_proxy_id)
        fields = self.validate_fields(
            name, protocol, host, port, username, password, config=config, upstream_proxy_id=clean_upstream
        )
        p_id = uuid.uuid4().hex
        while self.get_proxy(p_id):
            p_id = uuid.uuid4().hex
        stamp = time.strftime('%Y-%m-%d %H:%M:%S')
        item = dict(id=p_id, created_at=stamp, updated_at=stamp, **fields)
        self.proxies.append(item)
        try:
            self._save()
        except Exception:
            self.proxies.remove(item)
            raise
        return item

    @staticmethod
    def parse_link(row, fallback_name='导入节点', *, allow_legacy=False):
        return _parse_link(row, fallback_name, allow_legacy=allow_legacy)

    @staticmethod
    def _merge_config_preserving_secrets(protocol, incoming_config, existing_item):
        """Merge incoming config with existing secret fields when blank during same-protocol edits."""
        merged = copy.deepcopy(incoming_config) if isinstance(incoming_config, dict) else {}
        if not existing_item or not isinstance(existing_item.get('config'), dict):
            return merged
        existing_proto = ProxyManager.normalize_protocol(existing_item.get('protocol', 'http'))
        if ProxyManager.normalize_protocol(protocol) != existing_proto:
            return merged
        old_cfg = existing_item['config']
        # Preserve hidden UUID if omitted/blank
        if not merged.get('uuid') and old_cfg.get('uuid'):
            merged['uuid'] = old_cfg['uuid']
        # Preserve hidden obfs_password if obfs is still enabled and obfs_password is omitted/blank
        if merged.get('obfs') and not merged.get('obfs_password') and old_cfg.get('obfs_password'):
            merged['obfs_password'] = old_cfg['obfs_password']
        return merged

    def prepare_update(self, proxy_id, fields):
        item = self.get_proxy(proxy_id)
        if not item:
            raise ValueError('代理节点不存在')
        allowed = {
            'name',
            'protocol',
            'host',
            'port',
            'username',
            'password',
            'clear_password',
            'link',
            'config',
            'upstream_proxy_id',
        }
        if set(fields) - allowed:
            raise ValueError('节点 ID 和创建时间不可修改')
        candidate = copy.deepcopy(item)
        legacy = item.get('protocol') in LEGACY_PROTOCOLS
        link = fields.get('link', '')

        if 'upstream_proxy_id' in fields:
            clean_upstream = self.validate_chain_assignment(proxy_id, fields.get('upstream_proxy_id'))
            if clean_upstream:
                candidate['upstream_proxy_id'] = clean_upstream
            else:
                candidate.pop('upstream_proxy_id', None)

        if link:
            linked = self.parse_link(link, fields.get('name', item['name']), allow_legacy=legacy)
            if 'name' in fields and link.strip() == self.get_proxy_link(item):
                # A node label is metadata. Keep the old connection URI and update
                # its untouched remark, while still checking every connection field.
                linked['name'] = fields['name']
            self.check_link_consistency(linked, fields, item)
            candidate.pop('config', None)
            candidate.update(linked)
        else:
            for key in ('name', 'protocol', 'host', 'port', 'username'):
                if key in fields:
                    candidate[key] = fields[key]
            if fields.get('clear_password') is True:
                candidate['password'] = ''
            elif fields.get('password') not in (None, ''):
                candidate['password'] = fields['password']
            if 'config' in fields:
                if fields['config'] is None:
                    candidate.pop('config', None)
                else:
                    candidate['config'] = self._merge_config_preserving_secrets(
                        candidate.get('protocol', 'http'), fields['config'], item
                    )
            elif self.normalize_protocol(candidate.get('protocol', 'http')) != self.normalize_protocol(item.get('protocol', 'http')):
                candidate.pop('config', None)

        keep_legacy = legacy and candidate.get('protocol') == item.get('protocol')
        validated = self.validate_fields(
            candidate.get('name', ''),
            candidate.get('protocol', 'http'),
            candidate.get('host', ''),
            candidate.get('port', 0),
            candidate.get('username', ''),
            candidate.get('password', ''),
            config=candidate.get('config'),
            upstream_proxy_id=candidate.get('upstream_proxy_id', ''),
            allow_legacy=keep_legacy,
        )
        candidate.pop('config', None)
        candidate.pop('upstream_proxy_id', None)
        candidate.update(validated)
        return candidate

    @staticmethod
    def check_link_consistency(linked, fields, existing=None):
        manual = copy.deepcopy(linked)
        checked = []
        for key in ('name', 'protocol', 'host', 'port', 'username'):
            if key in fields:
                manual[key] = fields[key]
                checked.append(key)
        if 'password' in fields or fields.get('clear_password') is True:
            if fields.get('clear_password') is True:
                manual['password'] = ''
            elif existing is not None and fields.get('password') in (None, ''):
                manual['password'] = existing.get('password', '')
            else:
                manual['password'] = fields.get('password', '')
            checked.append('password')
        if 'config' in fields and fields.get('config') is not None:
            merged_cfg = ProxyManager._merge_config_preserving_secrets(
                manual.get('protocol', 'http'), fields['config'], existing
            )
            manual['config'] = merged_cfg
            checked.append('config')

        keep_legacy = (
            existing is not None
            and manual.get('protocol') == existing.get('protocol')
            and existing.get('protocol') in LEGACY_PROTOCOLS
        )
        normalized = ProxyManager.validate_fields(
            manual.get('name', ''),
            manual.get('protocol', 'http'),
            manual.get('host', ''),
            manual.get('port', 0),
            manual.get('username', ''),
            manual.get('password', ''),
            config=manual.get('config'),
            allow_legacy=keep_legacy,
        )

        def comparable(key, value):
            if key == 'host':
                try:
                    return ipaddress.ip_address(value).compressed
                except ValueError:
                    return value.lower()
            if key == 'config':
                return value or {}
            return value

        labels = dict(
            name='节点名称',
            protocol='协议',
            host='地址',
            port='端口',
            username='用户名',
            password='密码',
            config='协议参数',
        )
        conflicts = [
            labels[key]
            for key in checked
            if comparable(key, normalized.get(key)) != comparable(key, linked.get(key))
        ]
        if conflicts:
            raise ValueError(
                '保存失败：节点链接与下方字段不一致（'
                + '、'.join(conflicts)
                + '）。请点击中间上下箭头同步转换，或清空链接后只用下方字段。'
            )

    def add_from_input(self, fields):
        allowed = {
            'name',
            'protocol',
            'host',
            'port',
            'username',
            'password',
            'link',
            'config',
            'upstream_proxy_id',
        }
        if set(fields) - allowed:
            raise ValueError('创建节点不能指定 ID 或创建时间')
        upstream_id = fields.get('upstream_proxy_id', '')
        if fields.get('link'):
            linked = self.parse_link(fields['link'], fields.get('name') or '导入节点')
            self.check_link_consistency(linked, fields)
            return self.add_proxy(
                linked['name'],
                linked['protocol'],
                linked['host'],
                linked['port'],
                linked.get('username', ''),
                linked.get('password', ''),
                config=linked.get('config'),
                upstream_proxy_id=upstream_id,
            )
        return self.add_proxy(
            fields.get('name', ''),
            fields.get('protocol', 'http'),
            fields.get('host', ''),
            fields.get('port', 0),
            fields.get('username', ''),
            fields.get('password', ''),
            config=fields.get('config'),
            upstream_proxy_id=upstream_id,
        )

    def _import_single_node(self, value, *, upstream_proxy_id=''):
        if not isinstance(value, dict):
            raise ValueError('代理文件格式无效')
        raw_proto = value.get('protocol', '')
        allow_legacy = self.normalize_protocol(raw_proto) in LEGACY_PROTOCOLS if isinstance(raw_proto, str) else False
        clean_upstream = self.validate_chain_assignment(None, upstream_proxy_id)
        fields = self.validate_fields(
            value.get('name', ''),
            raw_proto,
            value.get('host', ''),
            value.get('port', 0),
            value.get('username', ''),
            value.get('password', ''),
            config=value.get('config'),
            upstream_proxy_id=clean_upstream,
            allow_legacy=allow_legacy,
        )
        portable_id = value.get('id')
        if not isinstance(portable_id, str) or not re.fullmatch(r'[a-f0-9]{8,32}', portable_id):
            portable_id = None
        existing = self.get_proxy(portable_id) if portable_id else None

        def _same_node(a, b):
            for key in ('name', 'host', 'port', 'username', 'password'):
                if a.get(key, '') != b.get(key, ''):
                    return False
            if self.normalize_protocol(a.get('protocol', '')) != self.normalize_protocol(b.get('protocol', '')):
                return False
            if (a.get('config') or {}) != (b.get('config') or {}):
                return False
            if str(a.get('upstream_proxy_id') or '') != str(b.get('upstream_proxy_id') or ''):
                return False
            return True

        if existing and _same_node(existing, fields):
            return existing
        identifier = portable_id if portable_id and not existing else uuid.uuid4().hex
        while self.get_proxy(identifier):
            identifier = uuid.uuid4().hex
        stamp = time.strftime('%Y-%m-%d %H:%M:%S')
        item = dict(id=identifier, created_at=stamp, updated_at=stamp, **fields)
        self.proxies.append(item)
        return item

    def import_proxy(self, value):
        """Keep an unused portable ID; never overwrite a different existing node. Supports embedded upstream_chain."""
        if not isinstance(value, dict):
            raise ValueError('代理文件格式无效')
        original = copy.deepcopy(self.proxies)
        try:
            upstream_id = ''
            chain_hops = value.get('upstream_chain')
            if chain_hops is not None:
                if not isinstance(chain_hops, list) or len(chain_hops) > MAX_CHAIN_DEPTH - 1:
                    raise ValueError('导入的链式代理跳数无效')
                for hop in chain_hops:
                    imported_hop = self._import_single_node(hop, upstream_proxy_id=upstream_id)
                    upstream_id = imported_hop['id']
            leaf = self._import_single_node(value, upstream_proxy_id=upstream_id)
            self._save()
            return leaf
        except Exception:
            self.proxies = original
            self._save()
            raise

    def update_proxy(self, proxy_id, fields):
        candidate = self.prepare_update(proxy_id, fields)
        item = self.get_proxy(proxy_id)
        original = copy.deepcopy(item)
        candidate['updated_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
        item.clear()
        item.update(candidate)
        try:
            self._save()
        except Exception:
            item.clear()
            item.update(original)
            raise
        return item

    def delete_proxy(self, proxy_id):
        self.proxies = [p for p in self.proxies if p["id"] != proxy_id]
        self._save()
        return True

    def import_links(self, text):
        rows = split_import_lines(text)
        if not rows or len(rows) > 100:
            raise ValueError('请填写 1–100 个节点链接，每行一个')
        parsed_nodes = []
        for index, row in enumerate(rows, 1):
            try:
                parsed_nodes.append(self.parse_link(row, '导入节点-%d' % index))
            except ValueError as e:
                raise ValueError('第 %d 行：%s' % (index, e))
        original = list(self.proxies)
        try:
            return [
                self.add_proxy(
                    node['name'],
                    node['protocol'],
                    node['host'],
                    node['port'],
                    node.get('username', ''),
                    node.get('password', ''),
                    config=node.get('config'),
                )
                for node in parsed_nodes
            ]
        except Exception:
            self.proxies = original
            self._save()
            raise

    def get_proxy_url(self, p, *, remote_dns=True):
        if not p:
            return None
        proto = self.normalize_protocol(p.get("protocol", "http"))
        if is_singbox_protocol(proto):
            return build_link(p, remote_dns=False, include_name=False)
        if proto == 'socks5' and remote_dns:
            proto = 'socks5h'
        auth = ""
        if p.get("username"):
            pwd = p.get("password", "")
            auth = urllib.parse.quote(p['username'], safe='') + ':' + urllib.parse.quote(pwd, safe='') + '@'
        host = p['host']
        if ':' in host:
            host = '[' + host + ']'
        return f"{proto}://{auth}{host}:{p['port']}"

    def get_proxy_link(self, p):
        """Reconstruct an importable link from the node's current saved fields."""
        if not p:
            raise ValueError('代理节点不存在')
        return build_link(p, remote_dns=False, include_name=True)

    def test_proxy(self, p_or_id, *, config=None):
        effective_cfg = config if config is not None else self.config
        if isinstance(p_or_id, str):
            p = self.get_proxy(p_or_id)
        else:
            p = p_or_id
        if not p:
            return {"ok": False, "error": "代理未找到"}

        start_t = time.time()
        try:
            target = self.resolve_target(p, config=effective_cfg)
        except Exception as e:
            return {"ok": False, "error": str(e), "latency_ms": 0}

        if target['requires_singbox']:
            return self._test_proxy_via_bridge(target, start_t, config=effective_cfg)

        proxy_url = target['url']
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
                    "latency_ms": latency,
                }
            else:
                err = res.stderr.strip() or "连接超时或无响应"
                return {"ok": False, "error": err, "latency_ms": latency}
        except FileNotFoundError:
            return self._test_proxy_via_bridge(target, start_t, config=config)
        except Exception as e:
            return {"ok": False, "error": str(e), "latency_ms": 0}

    async def _probe_ip_via_http_proxy_async(self, bridge_url, start_t):
        probe_urls = (
            "https://api.ipify.org?format=json",
            "https://api4.ipify.org?format=json",
            "https://api.ip.sb/jsonip",
        )
        try:
            import aiohttp
        except ImportError:
            aiohttp = None
        if aiohttp is not None:
            last_err = "连接超时或无响应"
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=12, sock_connect=10), trust_env=False
            ) as client:
                for endpoint in probe_urls:
                    try:
                        async with client.get(endpoint, proxy=bridge_url) as response:
                            if response.status != 200:
                                last_err = f"HTTP {response.status}"
                                continue
                            data = await response.json(content_type=None)
                            ip = data.get("ip") if isinstance(data, dict) else None
                            if ip:
                                return {
                                    "ok": True,
                                    "ip": str(ip),
                                    "latency_ms": int((time.time() - start_t) * 1000),
                                }
                            last_err = "出口 IP 响应无效"
                    except Exception as exc:
                        last_err = str(exc) or type(exc).__name__
                        continue
            return {
                "ok": False,
                "error": last_err,
                "latency_ms": int((time.time() - start_t) * 1000),
            }
        # Fallback to curl against local unauthenticated loopback bridge
        run_kwargs = dict(stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=12)
        if os.name == 'nt' and hasattr(subprocess, 'CREATE_NO_WINDOW'):
            run_kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW
        last_err = "连接超时或无响应"
        for endpoint in probe_urls:
            try:
                res = subprocess.run(
                    ["curl", "-fsS", "-m", "10", "--noproxy", "", "--proxy", bridge_url, endpoint],
                    **run_kwargs,
                )
                if res.returncode == 0 and res.stdout:
                    data = json.loads(res.stdout)
                    ip = data.get("ip") if isinstance(data, dict) else None
                    if ip:
                        return {"ok": True, "ip": str(ip), "latency_ms": int((time.time() - start_t) * 1000)}
                last_err = res.stderr.strip() or last_err
            except Exception as exc:
                last_err = str(exc) or last_err
        return {"ok": False, "error": last_err, "latency_ms": int((time.time() - start_t) * 1000)}

    def test_proxy_via_url(self, bridge_url):
        import asyncio
        start_t = time.time()
        try:
            return asyncio.run(self._probe_ip_via_http_proxy_async(bridge_url, start_t))
        except Exception as e:
            return {"ok": False, "error": str(e), "latency_ms": int((time.time() - start_t) * 1000)}

    def _test_proxy_via_bridge(self, target, start_t, *, config=None):
        import asyncio
        from outbound_proxy import OutboundProxy

        async def probe():
            async with OutboundProxy(target, data_dir=self.data_dir, config=config) as bridge:
                return await self._probe_ip_via_http_proxy_async(bridge.url, start_t)

        try:
            return asyncio.run(probe())
        except Exception as e:
            return {"ok": False, "error": str(e), "latency_ms": int((time.time() - start_t) * 1000)}
