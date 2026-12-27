"""受管内容的完整清单与操作历史。此阶段只记录状态，不承诺整套恢复。

history.json 是操作及基准指针的单一写入点；清单按内容哈希不可变保存。
文件操作开始前写入 running，进程中断后保留为 interrupted，不虚构成功版本。
"""
import contextlib
import functools
import hashlib
import inspect
import json
import os
import re
import stat
import threading
import uuid
from pathlib import Path

from . import SIDES, SIDE_LABELS, scanner, utils

SCHEMA = 1
STATUS_LABELS = {
    "baseline": "已记录基准", "applied": "已应用", "no_changes": "无变化",
    "failed": "失败", "partial": "部分应用，需处理", "blocked": "需手动处理",
    "interrupted": "操作中断，需核对", "running": "执行中",
    "local_changes": "已应用，含未记录改动", "unverified": "已执行，状态未完整核实",
}
KIND_LABELS = {"mod": "MOD", "resourcepack": "资源包", "shader": "光影"}
OUTCOME_LABELS = {"ok": "完成", "blocked": "需手动处理", "failed": "失败"}
_SAFE_TOKEN_RE = re.compile(r"[A-Za-z0-9_.-]{1,150}")


class HistoryError(RuntimeError):
    pass


def _bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _hash(value):
    return hashlib.sha256(_bytes(value)).hexdigest()


def _is_link(path):
    st = path.lstat()
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _file_hash(path):
    before = path.stat()
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (
            after.st_size, after.st_mtime_ns, after.st_ino):
        raise OSError("file_changed")
    return digest.hexdigest(), after.st_size


def _content(path):
    if _is_link(path):
        raise OSError("linked_file")
    if path.is_file():
        digest, size = _file_hash(path)
        return {"sha256": digest, "size": size, "format": "file"}
    # 解压资源包也保存确定的树摘要；拒绝穿过任意子链接。
    members = []

    def walk(folder):
        before = folder.stat()
        for child in sorted(folder.iterdir(), key=lambda p: p.name):
            if _is_link(child):
                raise OSError("linked_file")
            relative = child.relative_to(path).as_posix()
            if child.is_dir():
                members.append({"name": relative + "/"})
                walk(child)
            elif child.is_file():
                digest, size = _file_hash(child)
                members.append({"name": relative, "sha256": digest, "size": size})
            else:
                raise OSError("unsupported_file")
        if before.st_mtime_ns != folder.stat().st_mtime_ns:
            raise OSError("directory_changed")

    walk(path)
    return {"sha256": _hash(members), "size": sum(m.get("size", 0) for m in members),
            "format": "directory", "members": members}


def _safe_token(value):
    text = str(value or "")
    return text if _SAFE_TOKEN_RE.fullmatch(text) else ""


def _source_ref(entry):
    # 不保存 URL、下载查询参数、配置或任意来源字段，避免凭据混入历史。
    if entry.get("kind") in ("resourcepack", "shader"):
        from . import packs as packmod, packs_wiki as packwiki, wiki as wikimod
        url = packmod.entry_auto_url(entry)
        if not url:
            return {"type": "manual"} if not entry.get("local") else {}
        host_kind = packmod.source_kind(url)
        if host_kind == "github":
            repo = wikimod.github_repo_from_url(url)
            if repo:
                owner, name = _safe_token(repo[0]), _safe_token(repo[1])
                if owner and name:
                    return {"type": "github", "owner": owner, "repo": name}
        elif host_kind == "modrinth":
            ref = packwiki.modrinth_ref(url)
            if ref:
                slug = _safe_token(ref[1])
                if slug:
                    return {"type": "modrinth", "project_id": slug}
        return {"type": "manual"}
    source = entry.get("source") or {}
    if not isinstance(source, dict):
        source = {}
    result = {}
    for key in ("owner", "repo", "project_id"):
        value = _safe_token(source.get(key))
        if value:
            result[key] = value
    kind = entry.get("source_type")
    if kind in ("github", "modrinth", "manual", "curseforge"):
        result["type"] = kind
    return result


def _root_digest(folder):
    try:
        resolved = folder.resolve()
    except OSError:
        resolved = folder
    return _hash(os.path.normcase(str(resolved)))


def capture(cfg, db, installed, packs):
    """只读扫描现有受管范围，未识别/忽略文件不纳入；不查询上游。"""
    from . import packs as packmod
    rows, roots, issues = {}, {}, []
    ignored_pre = scanner.ignored_keys(cfg.data.get("ignored_files"))

    def add(kind, side, entry, file, locked=False):
        mid = entry["id"]
        try:
            content = _content(file.path)
        except OSError:
            issues.append({"scope": f"{kind}:{side}", "id": mid,
                           "code": "file_unreadable_or_changed"})
            return
        key = f"{kind}:{side}:{mid}"
        row = rows.setdefault(key, {
            "key": key, "kind": kind, "side": side, "id": mid,
            "name": entry.get("name_cn") or entry.get("name_en") or mid,
            "source": _source_ref(entry), "locked": bool(locked), "files": [],
        })
        row["files"].append({"name": file.file_name, "version": file.version or "",
                             "enabled": getattr(file, "enabled", True), **content})

    for side in SIDES:
        folder = cfg.mods_dir(side)
        if not folder:
            continue
        scope = f"mod:{side}"
        roots[scope] = _root_digest(folder)
        try:
            if not folder.is_dir():
                raise OSError("directory_unavailable")
            files = scanner.scan_folder(folder, strict=True)
            scanner.match_all(files, db.all())
            for file in files:
                if file.mod_id and not scanner.is_file_ignored(
                        file.file_name, None, _precomputed=ignored_pre):
                    entry = db.get(file.mod_id)
                    if not entry:
                        continue
                    record = installed.merged_record(side, db.entry_ids(file.mod_id))
                    add("mod", side, entry, file, record.get("locked"))
        except OSError:
            issues.append({"scope": scope, "code": "directory_unavailable"})
    if packs is not None:
        for kind in packmod.DIR_NAMES:
            folder = packmod.resolve_pack_dir(cfg, kind)
            if not folder:
                continue
            scope = f"{kind}:client"
            roots[scope] = _root_digest(folder)
            try:
                if not folder.is_dir():
                    # 尚未创建的默认资源包目录不代表丢失已安装内容。
                    if packs.installed(kind) or cfg.pack_dir(kind):
                        raise OSError("directory_unavailable")
                    continue
                files = packmod.scan_pack_dir(folder, kind, with_size=False, strict=True)
                entries = packs.by_kind(kind, include_removed=True)
                inst_map = packs.installed(kind)
                for file in files:
                    mid, _quality = packmod.match_pack(file, entries)
                    if mid:
                        entry = packs.get(mid)
                        if not entry:
                            continue
                        rec = inst_map.get(mid) or {}
                        add(kind, "client", entry, file, locked=rec.get("locked"))
            except OSError:
                issues.append({"scope": scope, "code": "directory_unavailable"})
    for row in rows.values():
        row["files"].sort(key=lambda f: f["name"])
    return {"schema": SCHEMA, "roots": roots,
            "items": sorted(rows.values(), key=lambda row: row["key"]),
            "issues": sorted(issues, key=lambda issue: (issue["scope"], issue.get("id", "")))}


def diff(before, after):
    """名称不是内容身份；用精确文件、启用、锁定与来源引用比较。

    目录暂不可用或单文件读取异常时，不把该范围内的受管条目误判为本地删除或新增，
    通过 incomplete 与 unavailable_scopes 如实标出。
    """
    before_issues = (before or {}).get("issues") or []
    after_issues = (after or {}).get("issues") or []
    unavail_before = {i["scope"] for i in before_issues if not i.get("id")}
    unavail_after = {i["scope"] for i in after_issues if not i.get("id")}
    unreadable_before = {f"{i['scope']}:{i['id']}" for i in before_issues if i.get("id")}
    unreadable_after = {f"{i['scope']}:{i['id']}" for i in after_issues if i.get("id")}

    old = {r["key"]: r for r in (before or {}).get("items", [])}
    new = {r["key"]: r for r in (after or {}).get("items", [])}
    changes = []
    for key in sorted(old.keys() | new.keys()):
        a, b = old.get(key), new.get(key)
        scope = key.rsplit(":", 1)[0]
        if a and not b and (scope in unavail_after or key in unreadable_after):
            continue
        if b and not a and (scope in unavail_before or key in unreadable_before):
            continue
        if a and b and (key in unreadable_before or key in unreadable_after):
            continue
        if a and b and all(a.get(k) == b.get(k) for k in ("files", "source", "locked")):
            continue
        changes.append({"key": key, "action": "added" if not a else "removed" if not b else "changed",
                        "before": a, "after": b})
    return {"changes": changes,
            "scope_changed": bool(before and before.get("roots") != after.get("roots")),
            "incomplete": bool(before_issues or after_issues),
            "unavailable_scopes": sorted(unavail_before | unavail_after)}


def has_changes(delta):
    return bool(delta["changes"] or delta["scope_changed"] or delta["incomplete"])


def _scope_label(scope):
    kind, _, side = scope.partition(":")
    return f"{KIND_LABELS.get(kind, kind)} / {SIDE_LABELS.get(side, side)}"


def describe_delta(delta):
    lines = []
    if delta["scope_changed"]:
        lines.append("管理目录已改变。请核对新的管理范围，原基准仍保留。\n")
    if delta["incomplete"]:
        scopes = [_scope_label(s) for s in delta.get("unavailable_scopes") or ()]
        scope_note = f"（{'、'.join(scopes)} 目录暂不可用）" if scopes else ""
        lines.append(f"部分目录或文件无法完整读取{scope_note}；"
                     "不可用目录不视为本地删除，原基准与安装记录已保留，此结果不能确认为成功基准。\n")
    for change in delta["changes"]:
        row = change["after"] or change["before"]
        label = {"added": "新增", "removed": "移除", "changed": "变更"}[change["action"]]
        lines.append(f"{label} · {row['name']} · {KIND_LABELS.get(row['kind'], row['kind'])} / "
                     f"{SIDE_LABELS.get(row['side'], row['side'])}")
        for title, value in (("之前", change["before"]), ("之后", change["after"])):
            if value is None:
                lines.append(f"  {title}：未纳入受管清单")
                continue
            lines.append(f"  {title}：{'锁定' if value['locked'] else '未锁定'}")
            for file in value["files"]:
                lines.append(f"    {file['name']}  ·  {file['version'] or '版本未知'}  ·  "
                             f"{'启用' if file['enabled'] else '禁用'}")
                lines.append(f"    SHA-256  {file['sha256']}")
            if value.get("source"):
                source = value["source"]
                lines.append("    来源：" + " / ".join(str(v) for v in source.values()))
        lines.append("")
    if not lines:
        lines.append("受管内容与基准一致。")
    return "\n".join(lines)


def format_summary(snapshot):
    current, delta = snapshot["current"], snapshot["delta"]
    count = sum(len(row["files"]) for row in current["items"])
    base = snapshot["state"]["baseline"]
    suffix = "读取不完整" if delta["incomplete"] else f"本地改动 {len(delta['changes'])} 项"
    if delta["scope_changed"]:
        suffix += " · 管理目录已变更"
    return f"当前受管文件 {count} 个 · 基准 {base[:10] if base else '尚未建立'} · {suffix}"


def format_operation(service, op):
    before = service.manifest(op["before"]) if op.get("before") else None
    after = service.manifest(op["after"]) if op.get("after") else None
    lines = [
        op["label"],
        STATUS_LABELS.get(op["status"], op["status"]),
        f"开始：{op['started_at']}  完成：{op.get('finished_at') or '未完成'}",
        "方案版本：" + (op["version"][:10] if op.get("version") else "未产生新基准"),
        "",
    ]
    if after:
        lines.append(describe_delta(diff(before, after)))
    else:
        lines.append("操作未完整结束，请刷新并核对当前文件。")
    if op.get("events"):
        lines.append("\n逐项结果：")
        for event in op["events"]:
            outcome = OUTCOME_LABELS.get(event["outcome"], event["outcome"])
            parts = [event["label"]]
            if event.get("id"):
                parts.append(event["id"])
            if event.get("side"):
                parts.append(SIDE_LABELS.get(event["side"], event["side"]))
            parts.append(outcome)
            lines.append("  " + " · ".join(parts))
    return "\n".join(lines)


def format_history_report(service, snapshot):
    lines = [format_summary(snapshot), "", describe_delta(snapshot["delta"])]
    for issue in snapshot["current"]["issues"]:
        target = f" {issue['id']}" if issue.get("id") else ""
        lines.append(f"无法完整读取：{_scope_label(issue['scope'])}{target}")
    ops = list(reversed(snapshot["state"]["operations"]))
    lines.append("")
    lines.append(f"操作历史（共 {len(ops)} 条）：")
    if not ops:
        lines.append("  暂无记录。")
    for op in ops:
        status_text = STATUS_LABELS.get(op["status"], op["status"])
        ver_text = f"版本 {op['version'][:10]}" if op.get("version") else "无新基准"
        lines.append(f"  {op['started_at']}  {op['id'][:10]}  {op['label']}  "
                     f"{status_text}  [{ver_text}]")
        for event in op.get("events") or ():
            outcome = OUTCOME_LABELS.get(event["outcome"], event["outcome"])
            parts = [event["label"]]
            if event.get("id"):
                parts.append(event["id"])
            if event.get("side"):
                parts.append(SIDE_LABELS.get(event["side"], event["side"]))
            parts.append(outcome)
            lines.append("    - " + " · ".join(parts))
    lines.append("")
    lines.append("仅记录清单与操作历史；单文件恢复请使用备份管理。")
    return "\n".join(lines)


class History:
    def __init__(self, cfg, db, installed, packs=None):
        self.cfg, self.db, self.installed, self.packs = cfg, db, installed, packs
        self.root = cfg.data_dir / "history"
        self.path = self.root / "history.json"
        self._local = threading.local()

    def capture(self):
        return capture(self.cfg, self.db, self.installed, self.packs)

    def _load(self):
        if not self.path.exists():
            return {"schema": SCHEMA, "baseline": None, "operations": []}
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
            if state["schema"] != SCHEMA or not isinstance(state["operations"], list):
                raise ValueError()
            if any(not isinstance(op, dict) or not isinstance(op.get("status"), str)
                   or not isinstance(op.get("id"), str) for op in state["operations"]):
                raise ValueError()
            if state["baseline"] is not None:
                self.manifest(state["baseline"])
        except (OSError, ValueError, TypeError, KeyError):
            raise HistoryError("历史数据无法读取，已停止写入；原记录已保留，请检查数据文件。") from None
        changed = False
        for op in state["operations"]:
            if op["status"] == "running":
                op["status"] = "interrupted"
                changed = True
        if changed:
            self._save(state)
        return state

    def _save(self, state):
        utils.atomic_write_json(self.path, state)

    def _store_manifest(self, manifest):
        mid = _hash(manifest)
        path = self.root / "manifests" / f"{mid}.json"
        if path.exists():
            if self.manifest(mid) != manifest:
                raise HistoryError("历史清单校验失败，原文件已保留。")
        else:
            utils.atomic_write_json(path, manifest)
        return mid

    def manifest(self, mid):
        if not re.fullmatch(r"[a-f0-9]{64}", mid or ""):
            raise HistoryError("历史清单标识无效。")
        try:
            value = json.loads((self.root / "manifests" / f"{mid}.json").read_text(encoding="utf-8"))
            if _hash(value) != mid:
                raise ValueError()
            return value
        except (OSError, ValueError):
            raise HistoryError("历史清单缺失或校验失败；历史记录不等于备份文件，请保留原数据。") from None

    def _baseline(self, state, current, label):
        mid = self._store_manifest(current)
        op = {"id": uuid.uuid4().hex, "label": label, "started_at": utils.now_str(),
              "finished_at": utils.now_str(), "status": "baseline", "before": state["baseline"],
              "after": mid, "version": mid, "events": []}
        state["baseline"] = mid
        state["operations"].append(op)
        self._save(state)

    def status(self):
        with utils.file_lock(self.path):
            state = self._load()
            current = self.capture()
            if not state["operations"] and current["roots"] and not current["issues"]:
                self._baseline(state, current, "首次记录当前状态")
            baseline = self.manifest(state["baseline"]) if state["baseline"] else None
            return {"state": state, "current": current, "baseline": baseline,
                    "delta": diff(baseline, current)}

    def accept_current(self, *, expected):
        """用户审阅差异后显式记录；复核内容，不能接受审阅后发生的新变化。"""
        with utils.file_lock(self.path):
            state = self._load()
            current = self.capture()
            if _hash(current) != expected:
                raise HistoryError("本地状态在预览后发生变化，请刷新并重新核对。")
            if current["issues"] or not current["roots"]:
                raise HistoryError("目录或文件尚未完整读取，不能记录为成功基准。")
            if state["baseline"] and not has_changes(diff(self.manifest(state["baseline"]), current)):
                return False
            self._baseline(state, current, "确认本地改动")
            return True

    @contextlib.contextmanager
    def operation(self, label):
        active = getattr(self._local, "active", None)
        if active is not None:
            yield active
            return
        with utils.file_lock(self.path):
            state = self._load()
            before = self.capture()
            if not state["operations"] and before["roots"] and not before["issues"]:
                self._baseline(state, before, "首次记录当前状态")
            op = {"id": uuid.uuid4().hex, "label": label, "started_at": utils.now_str(),
                  "status": "running", "before": self._store_manifest(before),
                  "after": None, "version": None, "events": []}
            state["operations"].append(op)
            self._save(state)  # 失败在这里发生时，文件操作尚未开始。
            self._local.active = op
            raised = False
            try:
                yield op
            except BaseException as exc:
                raised = True
                op["error_type"] = type(exc).__name__
                raise
            finally:
                self._local.active = None
                try:
                    after = self.capture()
                    op["after"] = self._store_manifest(after)
                    op["finished_at"] = utils.now_str()
                    delta_op = diff(before, after)
                    mutated = bool(delta_op["changes"] or delta_op["scope_changed"])
                    failed = raised or any(e["outcome"] == "failed" for e in op["events"])
                    blocked = any(e["outcome"] == "blocked" for e in op["events"])
                    if failed or blocked:
                        op["status"] = "partial" if mutated else "failed" if failed else "blocked"
                    elif after["issues"] or before["issues"]:
                        op["status"] = "unverified"
                    elif not mutated:
                        op["status"] = "no_changes"
                    else:
                        base = self.manifest(state["baseline"]) if state["baseline"] else None
                        if has_changes(diff(base, before)) or before["roots"] != after["roots"]:
                            op["status"] = "local_changes"
                        else:
                            op["status"] = "applied"
                            op["version"] = op["after"]
                            state["baseline"] = op["after"]
                    self._save(state)
                except (OSError, HistoryError) as exc:
                    # 不把已落盘内容误报成可安全重试的“安装失败”。running 记录仍在磁盘。
                    if not raised:
                        raise HistoryError("文件操作已执行，但历史未能完整保存；请先核对当前状态，勿直接重复操作。") from exc

    def event(self, label, result, *, item_id="", side=""):
        op = getattr(self._local, "active", None)
        if op is None:
            return
        action, outcome = "completed", "ok"
        if isinstance(result, dict):
            action = result.get("action", "completed")
            if result.get("error") or action == "error":
                outcome = "failed"
            elif result.get("leftover") or result.get("skipped") or action in (
                    "manual", "manual_downgrade", "skipped_incompatible",
                    "nobackup", "skipped", "skip"):
                outcome = "blocked"
        elif isinstance(result, tuple) and result and isinstance(result[0], bool):
            outcome = "ok" if result[0] else "failed"
        elif isinstance(result, bool):
            outcome = "ok" if result else "failed"
        elif isinstance(result, list):
            for part in result:
                if isinstance(part, dict):
                    part_id = part.get("mod_id") or part.get("pack_id") or part.get("id") or item_id
                    self.event(label, part, item_id=part_id, side=part.get("side", side))
            return
        op["events"].append({"label": label, "id": item_id, "side": side,
                              "action": action, "outcome": outcome})


def attach(cfg, db, installed, packs=None):
    service = History(cfg, db, installed, packs)
    cfg._history = service
    installed._history = service
    db._history = service
    if packs is not None:
        packs._history = service
    return service


def record(label, *, owner=0, emit="always"):
    """GUI/CLI 附加服务后，核心修改自动记录；嵌套调用共享同一操作。"""
    def decorate(fn):
        signature = inspect.signature(fn)

        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            service = getattr(args[owner], "_history", None)
            if service is None:
                return fn(*args, **kwargs)
            with service.operation(label) as op:
                arguments = signature.bind(*args, **kwargs).arguments
                item_id = arguments.get("mod_id") or arguments.get("pack_id") or ""
                entry = arguments.get("entry") or arguments.get("record")
                if isinstance(entry, dict):
                    item_id = entry.get("id") or entry.get("pack_id") or item_id
                if not item_id and isinstance(arguments.get("backup_path"), Path):
                    item_id = arguments["backup_path"].parent.name
                if not item_id and isinstance(arguments.get("file_name"), str):
                    item_id = arguments["file_name"]
                side = arguments.get("side", "")
                if not side:
                    kind = arguments.get("kind") or (
                        entry.get("kind") if isinstance(entry, dict) else "")
                    if kind in ("resourcepack", "shader", "resourcepacks", "shaderpacks"):
                        side = "client"
                before_events = len(op["events"])
                try:
                    result = fn(*args, **kwargs)
                except BaseException:
                    service.event(label, {"action": "error"}, item_id=item_id, side=side)
                    raise
                if emit == "always" or (emit == "if_empty" and len(op["events"]) == before_events):
                    service.event(label, result, item_id=item_id, side=side)
                return result

        return wrapped
    return decorate


def job(owner, fn, label):
    """壳层把同一批的多次核心调用归入一条操作，不改变调用结果。"""
    def work():
        service = getattr(owner, "history", None)
        if service is None:
            return fn()
        with service.operation(label) as op:
            before_events = len(op["events"])
            result = fn()
            has_fail_event = any(e["outcome"] == "failed" for e in op["events"][before_events:])
            if not has_fail_event and (
                    (isinstance(result, dict) and result.get("fail"))
                    or (isinstance(result, int) and not isinstance(result, bool) and result)):
                service.event(label, {"action": "error"})
            return result
    return work
