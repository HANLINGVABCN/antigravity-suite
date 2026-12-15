"""A shared local conversation library, separate from every account's credentials."""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

from platform_support.fs import safe_ensure_dir, safe_own_tree, sqlite_ro_uri

DIRECTORIES=('conversations','brain')
DATABASE='conversation_summaries.db'
HISTORY_ENTRIES=frozenset((*DIRECTORIES,DATABASE,DATABASE+'-wal',DATABASE+'-shm',DATABASE+'-journal'))


def _quote_ident(name):
    return '"' + str(name).replace('"', '""') + '"'


def _safe_column_type(raw):
    text = (raw or '').strip().upper()
    if text in ('INTEGER', 'INT', 'TEXT', 'REAL', 'BLOB', 'NUMERIC', ''):
        return text or 'BLOB'
    return 'BLOB'


def _existing_is_newer(existing_val, incoming_val):
    if existing_val is None:
        return False
    if incoming_val is None:
        return True
    try:
        return float(existing_val) >= float(incoming_val)
    except (TypeError, ValueError):
        return str(existing_val) >= str(incoming_val)


class SharedHistory:
    def __init__(self,data_dir):
        self.data_dir=Path(data_dir)
        self.legacy_root=self.data_dir/'shared-history'
        self.location=self.data_dir/'history-location.json'
        self.root=Path(json.loads(self.location.read_text(encoding='utf-8'))['root']) if self.location.is_file() else self.legacy_root
        self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        for name in DIRECTORIES:(self.root/name).mkdir(exist_ok=True,mode=0o700)

    def use_native(self,native):
        """Fix the library at the original client's directory; no ongoing syncing."""
        native=Path(native)
        if native.is_symlink():raise ValueError('聊天目录不能是符号链接')
        linked=[native/name for name in (*DIRECTORIES,DATABASE) if (native/name).is_symlink()]
        if linked:
            parents={p.resolve().parent for p in linked}
            if len(linked)!=3 or len(parents)!=1:raise ValueError('旧聊天链接指向不同位置，请先恢复原目录')
            native=next(iter(parents))
        native=native.resolve()
        if self.location.is_file() and self.root.resolve()!=native:raise ValueError('聊天库位置已固定，不能随账号改变')
        native.mkdir(parents=True,exist_ok=True,mode=0o700)
        for name in DIRECTORIES:
            path=native/name
            if path.is_symlink():raise ValueError('聊天目录入口不能指向其他库')
            path.mkdir(exist_ok=True,mode=0o700)
        self.root=native
        from history_transfer import recover
        recover(self)
        if not self.location.exists():
            from config import atomic_json
            atomic_json(self.location,dict(version=2,root=str(native)))

    def prepare_import(self,sources,mode):
        from history_transfer import HistoryTransfer
        return HistoryTransfer(self,sources,mode)

    def merge_tree(self,source,dest):
        source,dest=Path(source),Path(dest)
        if not source.is_dir() or source.is_symlink():return
        for item in source.rglob('*'):
            if item.is_symlink():continue
            rel=item.relative_to(source);target=dest/rel
            if item.is_dir():target.mkdir(parents=True,exist_ok=True)
            elif item.is_file():
                target.parent.mkdir(parents=True,exist_ok=True)
                if target.exists():
                    if hashlib.sha256(item.read_bytes()).digest()==hashlib.sha256(target.read_bytes()).digest():continue
                    # Preserve both versions when duplicate IDs differ; newest is active.
                    conflict=self.root/'conflicts'/str(time.time_ns())/rel
                    conflict.parent.mkdir(parents=True,exist_ok=True)
                    older,newer=(target,item) if item.stat().st_mtime>=target.stat().st_mtime else (item,target)
                    shutil.copy2(older,conflict)
                    if newer==target:continue
                shutil.copy2(item,target)

    def merge_database(self,source,target=None):
        source=Path(source);target=Path(target) if target is not None else self.root/DATABASE
        if not source.is_file() or source.is_symlink():return
        # Snapshot through SQLite so committed WAL data is included.
        with tempfile.TemporaryDirectory(dir=self.root,prefix='.db-import-') as tmp:
            snapshot=Path(tmp)/'source.db'
            src=sqlite3.connect(sqlite_ro_uri(source),uri=True)
            backup=sqlite3.connect(snapshot)
            try:src.backup(backup)
            finally:backup.close();src.close()
            incoming=sqlite3.connect(snapshot);incoming.row_factory=sqlite3.Row
            incoming.execute('PRAGMA trusted_schema = OFF')
            incoming.execute('PRAGMA query_only = ON')
            outgoing=None
            try:
                exists=incoming.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='conversation_summaries'").fetchone()
                if not exists:return
                incoming_info=incoming.execute('PRAGMA table_info(conversation_summaries)').fetchall()
                incoming_cols=[row[1] for row in incoming_info]
                if 'conversation_id' not in incoming_cols:raise ValueError('无法合并对话索引，请保留备份并检查版本')
                created_fresh=not target.exists()
                outgoing=sqlite3.connect(target)
                outgoing.execute('PRAGMA trusted_schema = OFF')
                if created_fresh:
                    col_defs=[]
                    for row in incoming_info:
                        col_name=row[1]
                        col_type=_safe_column_type(row[2])
                        pk=' PRIMARY KEY' if col_name=='conversation_id' else ''
                        col_defs.append(_quote_ident(col_name)+' '+col_type+pk)
                    outgoing.execute('CREATE TABLE IF NOT EXISTS conversation_summaries ('+', '.join(col_defs)+')')
                target_columns={row[1] for row in outgoing.execute('PRAGMA table_info(conversation_summaries)')}
                columns=[c for c in incoming_cols if c in target_columns]
                if 'conversation_id' not in columns:raise ValueError('无法合并对话索引，请保留备份并检查版本')
                fields=','.join(_quote_ident(c) for c in columns)
                query='INSERT OR REPLACE INTO conversation_summaries ('+fields+') VALUES ('+','.join('?' for _ in columns)+')'
                for row in incoming.execute('SELECT '+fields+' FROM conversation_summaries'):
                    existing=outgoing.execute('SELECT last_modified_time FROM conversation_summaries WHERE conversation_id=?',(row['conversation_id'],)).fetchone()
                    if existing and 'last_modified_time' in columns and _existing_is_newer(existing[0], row['last_modified_time']):continue
                    outgoing.execute(query,tuple(row[c] for c in columns))
                # Merge the search index through its public FTS table, never shadow tables.
                fts=incoming.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='conversations_fts'").fetchone()
                if created_fresh and fts and isinstance(fts[0],str) and re.match(r'(?i)^\s*CREATE\s+VIRTUAL\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?["`]?conversations_fts["`]?\s+USING\s+fts[45]\s*\([^;]+\)\s*$',fts[0].strip()):
                    try:outgoing.execute(fts[0])
                    except sqlite3.Error:pass
                target_fts=outgoing.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='conversations_fts'").fetchone()
                if fts and target_fts:
                    src_columns=[r[1] for r in incoming.execute('PRAGMA table_info(conversations_fts)')]
                    dst_columns=[r[1] for r in outgoing.execute('PRAGMA table_info(conversations_fts)')]
                    if src_columns==dst_columns and 'conversation_id' in src_columns:
                        names=','.join(_quote_ident(c) for c in src_columns)
                        for (cid,) in incoming.execute('SELECT DISTINCT conversation_id FROM conversations_fts'):
                            if outgoing.execute('SELECT 1 FROM conversations_fts WHERE conversation_id=? LIMIT 1',(cid,)).fetchone():continue
                            rows=incoming.execute('SELECT '+names+' FROM conversations_fts WHERE conversation_id=?',(cid,))
                            outgoing.executemany('INSERT INTO conversations_fts ('+names+') VALUES ('+','.join('?' for _ in src_columns)+')',[tuple(r) for r in rows])
                outgoing.commit()
                if created_fresh:
                    os.chmod(target,0o600)
            finally:
                incoming.close()
                if outgoing is not None:outgoing.close()

    def merge_native(self,native):
        native=Path(native)
        for name in DIRECTORIES:self.merge_tree(native/name,self.root/name)
        self.merge_database(native/DATABASE)
    def sync_native(self,native,uid=None):
        """Merge history while stopped without linking a user's HOME into root data."""
        native=Path(native);native.mkdir(parents=True,exist_ok=True)
        self.merge_native(native)
        for name in DIRECTORIES:
            (native/name).mkdir(exist_ok=True)
            self.merge_tree(self.root/name,native/name)
        database=self.root/DATABASE
        if database.is_file():self.merge_database(database,native/DATABASE)
        if uid is not None and hasattr(os,'geteuid') and os.geteuid()==0:
            safe_ensure_dir(native, mode=0o700, uid=uid)
            paths=[native/name for name in DIRECTORIES]+[native/DATABASE]
            for path in paths:
                if path.exists() and not path.is_symlink():
                    safe_own_tree(path, uid)

    def attach(self,home):
        native=Path(home)/'.gemini/antigravity'
        native.mkdir(parents=True,exist_ok=True,mode=0o700)
        for name in DIRECTORIES:
            path=native/name;target=self.root/name
            if path.is_symlink():
                if path.resolve()!=target.resolve():raise ValueError('对话库链接指向其他目录')
                continue
            if path.exists():
                self.merge_tree(path,target)
                backup=self.root/'migration-backups'/str(time.time_ns())/name
                backup.parent.mkdir(parents=True,exist_ok=True);shutil.move(str(path),str(backup))
            path.symlink_to(target.resolve(),target_is_directory=True)
        db=native/DATABASE
        if not db.is_symlink():
            if db.exists():
                self.merge_database(db)
                backup=self.root/'migration-backups'/str(time.time_ns());backup.mkdir(parents=True)
                for suffix in ('','-wal','-shm','-journal'):
                    file=native/(DATABASE+suffix)
                    if file.exists() and not file.is_symlink():shutil.move(str(file),str(backup/file.name))
            db.symlink_to((self.root/DATABASE).resolve())
        elif db.resolve()!=(self.root/DATABASE).resolve():raise ValueError('对话索引链接指向其他目录')

    def summary(self):
        return dict(shared=True,conversations=sum(1 for p in (self.root/'conversations').glob('*') if p.is_file()),
                    brain_sessions=sum(1 for p in (self.root/'brain').iterdir() if p.is_dir()))
    def backup_database(self, target):
        source=self.root/DATABASE
        if not source.is_file():return False
        src=sqlite3.connect(sqlite_ro_uri(source),uri=True)
        dest=sqlite3.connect(target)
        try:src.backup(dest)
        finally:dest.close();src.close()
        return True
