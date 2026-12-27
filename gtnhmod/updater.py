"""编排层：注册表构建、检查更新、安装/更新、启用禁用、未受管管理。

壳（CLI/GUI）只调本模块；所有交互经 UIProtocol（见 ui.py）。
"""
import json
import os
import re
import shutil
import time
from pathlib import Path

from . import SIDES, SIDE_LABELS, utils
from . import downloader, installed as installed_mod, scanner, sources
from . import wiki as wikimod
from .history import record
from .sources import Source, UpdateInfo
from .versions import (VersionParseError, compare, order_key, parse_version,
                       split_mc_mod_version)

IGNORED_HINT = "（已忽略）"


def _update_target_context(cfg, db, installed, side, mod_id, names):
    """只校验已检查项目的已知文件，不重新遍历 MOD 目录或查询上游。"""
    entry, folder = db.get(mod_id), cfg.mods_dir(side)
    if not entry or not folder or not names:
        raise ValueError("安装目录或条目已变化")
    files = []
    for name in names:
        path = folder / name
        if path.resolve().parent != folder.resolve() or path.is_symlink():
            raise ValueError("文件位置已变化")
        stat = path.stat()
        files.append((name, stat.st_size, stat.st_mtime_ns, stat.st_ino))
    ignored_entries = cfg.data.get("ignored_files") or []
    return {
        "directory": str(folder.resolve()), "files": files,
        "locked": bool(installed.merged_record(side, db.entry_ids(mod_id)).get("locked")),
        "ignored": any(scanner.is_file_ignored(name, ignored_entries) for name in names),
        "source": json.dumps({key: entry.get(key) for key in
            ("source_type", "source", "urls", "group", "compat")}, sort_keys=True),
        "gtnh_version": cfg.data.get("gtnh_version") or "",
    }


def check_update_plan(cfg, db, installed, *, progress_cb=None, target_mod_ids=None):
    """一次检查产生展示结果、可执行资产和本地状态快照。

    target_mod_ids 给定时只检查这些 MOD（全部更新/更新选中按需获取下载信息）。"""
    checked_at = time.monotonic()
    registry = build_registry(cfg, db, installed)
    context = {}
    for side, rows in registry.items():
        for mid, state in rows.items():
            if target_mod_ids is not None and mid not in target_mod_ids:
                continue
            if state["enabled"] and not state["locked"]:
                names = [state["file_name"], *(state.get("duplicates") or [])]
                context[(side, mid)] = _update_target_context(cfg, db, installed, side, mid, names)
    plan = build_update_plan(cfg, db, installed, registry=registry, progress_cb=progress_cb,
                             target_mod_ids=target_mod_ids)
    dirty = False
    for item in plan:
        if item.get("target_version") and item["action"] != "error":
            options, _ = item["prefetched"]
            published = options[0].get("published_at") if options else None
            for side in item["sides"]:
                cands = [c.file_name for c in (options[0].get("candidates") or []) if getattr(c, "file_name", None)] if options else None
                installed.touch_checked(side, item["mod_id"], item["target_version"],
                                        remote_date=published, remote_assets=cands, save=False)
                dirty = True
    if dirty:
        installed.save()
    return {"plan": plan, "checked_at": checked_at, "context": context}


def validate_checked_updates(cfg, db, installed, snapshot, plan):
    """返回失效原因；失效只提示重新检查，绝不隐式发起新查询。

    结果不按时间过期：只要相关文件、目录、锁定和下载源与检查时一致，
    检查得到的资产就仍可执行；下载内容在落盘前另有校验。"""
    if not snapshot:
        return "尚未检查更新，请先点击“检查更新”。"
    for item in plan:
        for side in item["sides"]:
            old = snapshot["context"].get((side, item["mod_id"]))
            try:
                current = _update_target_context(cfg, db, installed, side, item["mod_id"],
                                                 [row[0] for row in old["files"]]) if old else None
            except (OSError, ValueError):
                current = None
            if current != old or current is None or current["locked"] or current["ignored"]:
                return f'{item["name"]} 的文件、锁定或下载源设置已变化，请重新点击“检查更新”。'
    return None


def split_checked_updates(cfg, db, installed, snapshot, plan):
    """把计划分成仍有效与检查后已变化两组；变化的条目需重新检查，不影响其余条目。"""
    valid, changed = [], []
    for item in plan:
        bad = validate_checked_updates(cfg, db, installed, snapshot, [item])
        (changed if bad else valid).append(item)
    return valid, changed


def _log_op(cfg, msg: str) -> None:
    """写操作日志（data/logs/operations.log），失败静默。"""
    utils.append_log(cfg.data_dir, msg)


# ---------- GTNH 版本兼容 ----------

def _opt_parse(s):
    """解析版本；空/不可解析返回 None。"""
    if not s:
        return None
    try:
        return parse_version(s)
    except VersionParseError:
        return None


def _mod_pattern_match(pattern: str, version: str) -> bool:
    """版本模式匹配：'0.2.0pXX' 匹配 '0.2.0p44'；'1.9' 匹配 '1.9'/'1.9.1'。"""
    p = re.sub(r"p\d+|pxx", "p", (pattern or "").strip().lstrip("v").lower())
    v = re.sub(r"p\d+|pxx", "p", (version or "").strip().lstrip("v").lower())
    if not p or not v:
        return False
    return p == v or v.startswith(p + ".") or v.startswith(p + "-")


def match_compat(compat_rules: list, gtnh_version: str, mod_version: str) -> str:
    """判断某 mod 版本是否适配当前 GTNH 版本。

    返回 compatible / incompatible / unknown（无规则或无法解析时）。
    """
    if not gtnh_version or not compat_rules:
        return "unknown"
    g = _opt_parse(gtnh_version)
    v = _opt_parse(mod_version)
    if g is None or v is None:
        return "unknown"
    known, bad = False, False
    for r in compat_rules:
        if r["kind"] == "range":
            if not _mod_pattern_match(r["mod_ver"], mod_version):
                continue
            known = True
            lo, hi = _opt_parse(r.get("min")), _opt_parse(r.get("max"))
            if (lo is not None and compare(g, lo) < 0) or (hi is not None and compare(g, hi) > 0):
                bad = True
        elif r["kind"] == "gtnh_min":
            gv = _opt_parse(r.get("gtnh"))
            if gv is None or compare(g, gv) < 0:
                continue
            known = True
            mm = _opt_parse(r.get("mod_min"))
            if mm is not None and compare(v, mm) < 0:
                bad = True
        elif r["kind"] == "gtnh_max":
            gv = _opt_parse(r.get("gtnh"))
            if gv is None or compare(g, gv) > 0:
                continue
            known = True
            mm = _opt_parse(r.get("mod_max"))
            if mm is not None and compare(v, mm) > 0:
                bad = True
    if bad:
        return "incompatible"
    return "compatible" if known else "unknown"


def list_install_options(entry: dict, cfg, db=None, *, force: bool = False) -> tuple:
    """列出可安装/更新的版本（最新在前），并标注适配性与推荐。

    返回 (options, error)：error 非空时 options 为空（网络/限流等原因），
    调用方应把真实原因展示给用户，而不是把错误当成"无版本可用"。
    传入 db 时会从下载资产文件名学习该mod的真实jar命名（存入aliases），
    并缓存最新版发布时间（供「可添加MOD」按更新时间排序）。
    """
    source = Source.from_entry(entry, cfg)
    try:
        options = source.list_versions(force=force)
    except Exception as e:
        return [], str(e)
    # 从首个有资产的版本学习真实jar命名（供以后扫描精确匹配）
    if db is not None:
        for o in options:
            if o.candidates:
                _learn_asset_name(db, entry, o.candidates[0].file_name)
                break
        # 缓存最新版发布时间（供「可添加MOD」按更新时间排序）
        if options and options[0].published_at:
            _touch_release_date(db, entry, options[0].published_at)
    gtnh = (cfg.data.get("gtnh_version") or "").strip()
    compat_rules = entry.get("compat") or []
    result = []
    for i, o in enumerate(options):
        # 版本自述（GitHub release body）里的兼容说明优先于wiki条目级规则
        body_rules = wikimod.parse_compat(o.body or "") if o.body else []
        if body_rules:
            compat = match_compat(body_rules, gtnh, o.version)
        else:
            compat = match_compat(compat_rules, gtnh, o.version)
        result.append({
            "version": o.version,
            "tag": o.tag or o.version,
            "body": o.body,
            "candidates": o.candidates,
            "compat": compat,
            "recommended": False,
            "latest": i == 0,
            "target_status": o.target_status,
            "target_reason": o.target_reason,
            "prerelease": o.prerelease,
            "published_at": o.published_at,
            "asset_ambiguous": o.asset_ambiguous,
        })
    if not result:
        return [], None
    # 默认仅标记最新 GTNH 目标；兼容描述不影响选择。
    if result[0].get("target_status") == "eligible":
        result[0]["recommended"] = True
    return result, None


def get_available_versions(entry: dict, cfg, db=None, *, force: bool = False) -> list:
    """兼容包装：只返回版本列表（出错时为空列表）。新代码请用 list_install_options。"""
    return list_install_options(entry, cfg, db, force=force)[0]


def _pick_default_option(options: list, old_version: str | None = None) -> tuple:
    """发布顺序已经由源确定；平台限制是硬约束，兼容描述仅提示。"""
    if not options:
        return None, "没有可用发布"
    chosen = options[0]
    if chosen.get("target_status", "unknown") != "eligible":
        return None, chosen.get("target_reason") or "游戏平台需确认"
    if chosen.get('asset_ambiguous'):
        return None, "同一发布有多个下载资产，请手动选择具体 jar"
    note = chosen.get("target_reason") or ""
    if chosen.get("compat") == "incompatible":
        note = "；".join(x for x in (note, "发布说明提示可能不兼容（仅供参考，仍使用最新 GTNH 发布）") if x)
    return chosen, note


def scan_sides(cfg, db, *, strict: bool = False) -> dict:
    """扫描两端 mods 目录并匹配 db，返回 {side: [InstalledFile]}。"""
    result = {}
    for side in SIDES:
        folder = cfg.mods_dir(side)
        files = scanner.scan_folder(folder, strict=strict) if folder else []
        scanner.match_all(files, db.all())
        result[side] = files
    return result


def unmatched_files(cfg, db) -> dict:
    """两端未匹配且未忽略的 jar，返回 {side: [InstalledFile]}。"""
    ignored_pre = scanner.ignored_keys(cfg.data.get("ignored_files"))
    result = {}
    for side, files in scan_sides(cfg, db).items():
        result[side] = [
            f for f in files
            if not f.mod_id and not scanner.is_file_ignored(f.file_name, None, _precomputed=ignored_pre)
        ]
    return result


def reconcile_installed(cfg, db, installed) -> int:
    """用磁盘扫描校正 installed.json（清理手动删除jar或已忽略文件留下的残留记录）。

    在程序启动时调用一次。只处理已配置目录的端别——未配置目录时扫描结果
    为空，若照常校正会把该端别的记录全部误删。返回清理的记录数。
    """
    ignored_pre = scanner.ignored_keys(cfg.data.get("ignored_files"))
    scan = {
        side: [
            f for f in files
            if not scanner.is_file_ignored(f.file_name, None, _precomputed=ignored_pre)
        ]
        for side, files in scan_sides(cfg, db, strict=True).items()
        if cfg.mods_dir(side) and cfg.mods_dir(side).is_dir()
    }
    if not scan:
        return 0
    before = sum(len(installed.all_ids(side)) for side in scan)
    scanner.reconcile(scan, installed)
    removed = before - sum(len(installed.all_ids(side)) for side in scan)
    if removed:
        _log_op(cfg, f"校正已安装记录：清理 {removed} 条磁盘上已不存在或已忽略的记录")
    return removed


def startup_maintenance(cfg, db, installed) -> None:
    """程序启动维护：校正已安装记录、清理积压备份、清扫孤儿临时文件。"""
    try:
        # 先迁移目录身份与安装增量状态，再扫描校正，避免旧 ID 的锁定/缓存被当残留清掉。
        if db.catalog_dirty:
            db.save(backup=True)
            for repair in db.catalog_repairs:
                _log_op(cfg, repair)
        installed.remap_ids(db.id_redirects())
        reconcile_installed(cfg, db, installed)
        prune_all_backups(cfg)
        n = utils.clean_orphan_tmp(cfg.cache_dir)
        if n:
            _log_op(cfg, f"清扫孤儿下载临时文件 {n} 个")
    except OSError as e:
        _log_op(cfg, f"启动维护失败: {e}")


def _norm_asset_name(name: str) -> str:
    """规范化资产文件名（剥离 .disabled 并转小写），用于比对本地文件与远端发布资产。"""
    s = (name or "").strip()
    if s.lower().endswith(".disabled"):
        s = s[:-9]
    return s.lower()


def _is_same_remote_asset(file_name: str, inst: dict, latest: str) -> bool:
    """本地文件恰好匹配上次检查到的最新发布资产（含伴随库如 gtnrlib），或版本已与 latest 一致。"""
    norm = _norm_asset_name(file_name)
    if not norm:
        return False
    remote_assets = [_norm_asset_name(a) for a in (inst.get("last_remote_assets") or []) if a]
    if norm in remote_assets:
        return True
    if _norm_asset_name(inst.get("file_name") or "") == norm and inst.get("parsed_version") and latest:
        try:
            if compare(latest, inst["parsed_version"]) == 0:
                return True
        except VersionParseError:
            pass
    return False


def build_registry(cfg, db, installed) -> dict:
    """构建已安装注册表：{side: {mod_id: state}}，以磁盘扫描为准。

    已剔除（ignored_files）的 jar 不出现；同一mod多个jar时取版本最高者，
    其余记入 state["duplicates"] 供界面提示。
    """
    ignored_pre = scanner.ignored_keys(cfg.data.get("ignored_files"))
    reg = {}
    for side, files in scan_sides(cfg, db).items():
        by_mod: dict = {}
        for f in files:
            if not f.mod_id or scanner.is_file_ignored(f.file_name, None, _precomputed=ignored_pre):
                continue
            by_mod.setdefault(f.mod_id, []).append(f)
        side_reg = {}
        for mod_id, fs in by_mod.items():
            # 名称匹配更可靠的文件优先，其次才比版本：避免模糊命中的
            # 他人 jar 因版本号更高被当成当前使用的文件。
            rank = {"exact": 0, "prefix": 1, "abbrev": 2}
            ordered = sorted(_sort_files_by_version(fs),
                             key=lambda x: rank.get(x.match_quality, 3))
            f = ordered[0]
            entry = db.get(f.mod_id) or {}
            inst = installed.merged_record(side, db.entry_ids(f.mod_id))
            latest = inst.get("last_remote_version")
            status = "disabled" if not f.enabled else "installed"
            if f.enabled and latest and f.version and not _is_same_remote_asset(f.file_name, inst, latest):
                try:
                    if compare(latest, f.version) > 0:
                        status = "update_avail"
                        # 最新版存在但按 wiki 兼容规则不适配当前整合包 → 单独状态，
                        # 与"可更新"（全部更新会自动安装的）区分开，列表不再误导
                        compat = match_compat(entry.get("compat") or [],
                                              (cfg.data.get("gtnh_version") or "").strip(),
                                              latest)
                        if compat == "incompatible":
                            status = "update_incompat"
                except VersionParseError:
                    pass
            st = {
                "mod_id": f.mod_id,
                "name_en": entry.get("name_en") or f.mod_id,
                "name_cn": entry.get("name_cn") or "",
                "group": entry.get("group") or "?",
                "category": entry.get("category") or "?",
                "want_side": entry.get("side") or "both",
                "file_name": f.file_name,
                "version": f.version or "未知",
                "enabled": f.enabled,
                "locked": bool(inst.get("locked")),
                "status": status,
                "latest_version": latest,
                # 本地更新时间：jar 文件时间与工具记录时间取较新者
                "install_time": _local_update_str(f.path, inst),
            }
            if len(ordered) > 1:
                st["duplicates"] = [x.file_name for x in ordered[1:]]
            side_reg[f.mod_id] = st
        reg[side] = side_reg
    return reg


def build_merged_registry(cfg, db, installed) -> list:
    """合并注册表：一个 mod 一行（不区分端别重复显示）。

    安装端别分三类：both=双端 / client=仅客户端 / server=仅服务端。
    每行: {mod_id, name_en, name_cn, group, category, want_side,
          install_side, sides:{side: state}, status, locked, latest_version}
    """
    reg = build_registry(cfg, db, installed)
    merged: dict = {}
    for side in SIDES:
        for mod_id, st in reg[side].items():
            m = merged.setdefault(mod_id, {
                "mod_id": mod_id, "name_en": st["name_en"], "name_cn": st["name_cn"],
                "group": st["group"], "category": st["category"],
                "want_side": st["want_side"], "sides": {},
            })
            m["sides"][side] = st
    out = []
    for m in merged.values():
        sides = m["sides"]
        dups = {s: st.get("duplicates") for s, st in sides.items() if st.get("duplicates")}
        if dups:
            m["duplicates"] = dups
        if "client" in sides and "server" in sides:
            m["install_side"] = "both"
        elif "client" in sides:
            m["install_side"] = "client"
        else:
            m["install_side"] = "server"
        statuses = [st["status"] for st in sides.values()]
        if "update_avail" in statuses:
            m["status"] = "update_avail"
        elif "update_incompat" in statuses:
            m["status"] = "update_incompat"
        elif all(s == "disabled" for s in statuses):
            m["status"] = "disabled"
        else:
            m["status"] = "installed"
        m["locked"] = any(st["locked"] for st in sides.values())
        m["latest_version"] = next(
            (st["latest_version"] for st in sides.values() if st["latest_version"]), "")
        # 安装时间取两端最新者（ISO 字符串可直接比较排序）
        m["install_time"] = max(
            (st["install_time"] for st in sides.values() if st["install_time"]), default="")
        out.append(m)
    out.sort(key=lambda m: m["name_en"].lower())
    return out


def _local_update_str(path: Path, inst: dict) -> str:
    """本地更新时间：jar 文件时间与工具记录时间取较新者（ISO 字符串可直接比较）。

    文件时间覆盖手动替换的场景；工具记录（updated_at/install_date）覆盖
    restore/回滚等 copy2 保留旧 mtime 的场景。
    """
    try:
        mtime = utils.fmt_ts(path.stat().st_mtime)
    except OSError:
        mtime = ""
    rec = (inst.get("updated_at") or inst.get("install_date") or "")[:16]
    return max((x for x in (mtime, rec) if x), default="")


def _sort_files_by_version(files: list) -> list:
    """按文件版本降序排列（无法解析版本的排最后，保持原序）。"""
    parseable = [f for f in files if f.version and _opt_parse(f.version)]
    unparse = [f for f in files if not (f.version and _opt_parse(f.version))]
    parseable.sort(key=lambda f: parse_version(f.version).key(), reverse=True)
    ordered = parseable + unparse
    return [f for f in ordered if f.enabled] + [f for f in ordered if not f.enabled]


def find_installed_files(cfg, db, side: str, mod_id: str) -> list:
    """某端别某 mod 在磁盘上的所有匹配文件（版本降序）。"""
    entry = db.get(mod_id)
    mod_id = entry["id"] if entry else mod_id
    folder = cfg.mods_dir(side)
    if not folder:
        return []
    files = scanner.scan_folder(folder)
    scanner.match_all(files, db.all())
    hits = [f for f in files if f.mod_id == mod_id]
    return _sort_files_by_version(hits)


def find_installed_file(cfg, db, side: str, mod_id: str):
    """找到某端别某 mod 当前在磁盘上的代表文件（版本最高者）。失败返回 None。"""
    hits = find_installed_files(cfg, db, side, mod_id)
    return hits[0] if hits else None


@record("清理重复文件")
def backup_and_remove_extra(cfg, db, side: str, mod_id: str, extra) -> bool:
    """把同mod的冗余jar备份后移除（防双jar冲突）。返回是否成功。"""
    bak_dir = cfg.backup_dir / side / mod_id
    bak_dir.mkdir(parents=True, exist_ok=True)
    bak = downloader._unique_backup_path(bak_dir, extra.file_name)
    try:
        shutil.copy2(extra.path, bak)
        extra.path.unlink()
        _log_op(cfg, f"{SIDE_LABELS[side]} 清理重复jar {extra.file_name}（已备份）")
        return True
    except PermissionError:
        _log_op(cfg, f"{SIDE_LABELS[side]} 清理重复jar失败（文件被占用，请关闭游戏/服务端后重试）: {extra.file_name}")
        return False
    except OSError as e:
        _log_op(cfg, f"{SIDE_LABELS[side]} 清理重复jar失败: {extra.file_name}（{e}）")
        return False


@record("清理重复文件", emit="if_empty")
def cleanup_duplicates(cfg, db, installed, mod_id: str) -> dict:
    """清理某mod在所有端别的重复jar。返回结果dict。

    保留文件：优先工具记录（installed.json file_name，回滚后的版本意图），
    记录缺失/文件不在磁盘时退回版本最高者。
    """
    cleaned, skipped, kept = [], [], []
    for side in SIDES:
        hits = find_installed_files(cfg, db, side, mod_id)
        if not hits:
            continue
        keep = hits[0]  # 版本最高者
        rec_name = installed.merged_record(side, db.entry_ids(mod_id)).get("file_name")
        for h in hits:
            if h.file_name == rec_name:
                keep = h
                break
        kept.append(f"{SIDE_LABELS[side]}: {keep.file_name}")
        for extra in hits:
            if extra is keep:
                continue
            if backup_and_remove_extra(cfg, db, side, mod_id, extra):
                cleaned.append(f"{SIDE_LABELS[side]}: {extra.file_name}")
            else:
                skipped.append(f"{SIDE_LABELS[side]}: {extra.file_name}")
    return {"action": "cleaned" if cleaned else "none",
            "cleaned": cleaned, "skipped": skipped, "kept": kept}


def auto_install_sides(entry: dict, cfg) -> tuple:
    """按mod端别声明自动决定安装到哪些端别。返回 (sides列表, 提示)。

    both → 所有已设置目录的端别；client/server → 对应端别（目录未设置则提示）。
    """
    want = entry.get("side") or "both"
    note = ""
    if want == "both":
        sides = [s for s in SIDES if cfg.mods_dir(s) and cfg.mods_dir(s).is_dir()]
        missing = [SIDE_LABELS[s] for s in SIDES
                   if not (cfg.mods_dir(s) and cfg.mods_dir(s).is_dir())]
        if missing:
            note = f"{'、'.join(missing)}mods目录未设置，已跳过该端别"
    else:
        d = cfg.mods_dir(want)
        if d and d.is_dir():
            sides, note = [want], ""
        else:
            sides, note = [], f"{SIDE_LABELS[want]}mods目录未设置，无法安装"
    return sides, note


def set_name_cn(db, mod_id: str, name_cn: str) -> dict:
    """编辑条目中文名（可新增）。留空则恢复wiki原名。"""
    entry = db.get(mod_id)
    if not entry:
        return {"action": "error", "error": f"未知mod: {mod_id}"}
    name_cn = (name_cn or "").strip()
    db.update_entry(mod_id, {"name_cn": name_cn, "name_cn_override": bool(name_cn)})
    utils.append_log(db.path.parent,
                     f"编辑中文名 {entry.get('name_en') or mod_id} → {name_cn or '（恢复wiki原名）'}")
    return {"action": "saved", "name_cn": name_cn}


def entry_links(entry: dict) -> list:
    """条目的全部下载链接（含标签）。老数据无links字段时从分类url兜底重建。"""
    links = list((entry.get("urls") or {}).get("links") or [])
    if links:
        return links
    urls = entry.get("urls") or {}
    for key, label in (("github", "github"), ("curseforge", "curseforge"),
                       ("mcmod", "mcmod"), ("bilibili", "bilibili")):
        if urls.get(key):
            links.append({"url": urls[key], "label": label})
    return links


def _side_warning(entry: dict, side: str) -> str:
    want = entry.get("side") or "both"
    if want != "both" and want != side:
        return (f"注意：该mod标注为{SIDE_LABELS.get(want, want)}专用，"
                f"当前选择安装到{SIDE_LABELS[side]}")
    return ""


# ---------- 检查更新 ----------

def fetch_release_dates(cfg, entries, *, progress_cb=None, cancel_event=None,
                        timeout_seconds=90) -> dict:
    """并发获取 GitHub 发布时间，只返回结果，绝不在工作线程写 DB。

    调用者在自己的线程调用 ``apply_release_dates``，避免 GUI 后台任务与主线程
    同时读改写数据库。返回 ``{dates, errors, failed, checked}``。
    """
    import queue
    import threading
    import time

    targets = [entry for entry in entries if entry.get("source_type") == "github"]
    dates, errors = {}, {}
    if not targets:
        return {"dates": dates, "errors": errors, "failed": 0, "checked": 0}

    def _fetch(entry):
        mod_id = entry.get("id")
        try:
            info = Source.from_entry(entry, cfg).check(None, force=False)
            return mod_id, info.published_at, None
        except Exception as e:
            return mod_id, None, str(e)

    pending, completed = queue.Queue(), queue.Queue()
    stop = threading.Event()
    deadline = time.monotonic() + timeout_seconds
    for entry in targets:
        pending.put(entry)

    def cancelled():
        return stop.is_set() or (cancel_event is not None and cancel_event.is_set())

    def worker():
        while not cancelled() and time.monotonic() < deadline:
            try:
                entry = pending.get_nowait()
            except queue.Empty:
                return
            completed.put(_fetch(entry))

    # 这些线程只查询源和原子缓存，不修改安装文件或目录数据库。
    # ThreadPoolExecutor 会在解释器退出时等待请求，无法满足关闭只读查询的要求。
    for _ in range(min(4, len(targets))):
        threading.Thread(target=worker, daemon=True).start()
    remaining = {entry.get('id') for entry in targets}
    try:
        while remaining and not cancelled():
            wait = deadline - time.monotonic()
            if wait <= 0:
                break
            try:
                mod_id, published_at, error = completed.get(timeout=min(.1, wait))
            except queue.Empty:
                continue
            remaining.discard(mod_id)
            if error:
                errors[mod_id] = error
            elif published_at:
                dates[mod_id] = published_at
            if progress_cb:
                progress_cb(mod_id, published_at if not error else None)
    finally:
        stop.set()
    reason = '发布时间查询已取消' if cancel_event is not None and cancel_event.is_set() else '发布时间查询超时'
    errors.update({mod_id: reason for mod_id in remaining})
    return {"dates": dates, "errors": errors, "failed": len(errors),
            "checked": len(targets)}


def apply_release_dates(db, dates: dict) -> int:
    """在调用线程将已获取的发布时间应用到 DB，返回实际变更数。"""
    updated = 0
    for mod_id, published_at in (dates or {}).items():
        entry = db.get(mod_id)
        if entry and published_at and entry.get("release_date") != published_at:
            entry["release_date"] = published_at
            updated += 1
    if updated:
        db.save()
    return updated


def refresh_release_dates(cfg, db, *, progress_cb=None) -> dict:
    """兼容旧调用：抓取后在调用线程应用发布时间。"""
    result = fetch_release_dates(cfg, db.all(), progress_cb=progress_cb)
    return {"updated": apply_release_dates(db, result["dates"]),
            "failed": result["failed"]}


def check_updates(cfg, db, installed, *, sides=SIDES, force: bool = False,
                  progress_cb=None, only=None) -> list:
    """对已安装（未锁定）mod 跨端去重并并发查询最新版本。only=指定mod_id集合时只查这些。

    返回 [(side, mod_id, UpdateInfo|None, error_str|None)]。
    """
    import concurrent.futures

    results = []
    db_dirty = False
    inst_dirty = False
    ignored_pre = scanner.ignored_keys(cfg.data.get("ignored_files"))

    # 第一步：先扫描各端，搜集需要检查的目标并按 mod_id 去重跨端任务
    # items: mod_id -> {"entry": entry, "targets": [(side, version)]}
    to_check = {}
    for side in sides:
        folder = cfg.mods_dir(side)
        if not folder:
            continue
        files = scanner.scan_folder(folder)
        scanner.match_all(files, db.all())
        for f in files:
            if not f.mod_id or scanner.is_file_ignored(f.file_name, None, _precomputed=ignored_pre):
                continue
            if only is not None and f.mod_id not in only:
                continue
            if not f.enabled:
                continue
            entry = db.get(f.mod_id)
            if not entry:
                continue
            inst = installed.merged_record(side, db.entry_ids(f.mod_id))
            if inst.get("locked"):
                continue
            item = to_check.setdefault(f.mod_id, {"entry": entry, "targets": []})
            item["targets"].append((side, f.version))

    if not to_check:
        return []

    def _query_mod(mod_id, data):
        entry = data["entry"]
        source = Source.from_entry(entry, cfg)
        # 用首个目标版本作为参考版本
        ref_version = data["targets"][0][1] if data["targets"] else None
        try:
            info = source.check(ref_version, force=force)
            return mod_id, info, None
        except Exception as e:
            return mod_id, None, str(e)

    # 第二步：使用受控线程池（最多4并发）查询各 mod 源
    max_workers = min(4, max(1, len(to_check)))
    query_results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(_query_mod, mid, data): mid for mid, data in to_check.items()}
        for future in concurrent.futures.as_completed(futures):
            mid, info, err = future.result()
            query_results[mid] = (info, err)
            # 对该 mod 关联的所有端别通知进度
            if progress_cb:
                for side, _ in to_check[mid]["targets"]:
                    progress_cb(side, mid)

    # 第三步：按原来的端别和文件顺序聚合结果并记录 DB/installed
    for mod_id, data in to_check.items():
        info, err = query_results.get(mod_id, (None, "未获取到检查结果"))
        entry = data["entry"]
        if info:
            if info.latest_version:
                cands = [c.file_name for c in (info.candidates or []) if getattr(c, "file_name", None)]
                for side, _ in data["targets"]:
                    installed.touch_checked(side, mod_id, info.latest_version,
                                            remote_date=info.published_at, remote_assets=cands, save=False)
                inst_dirty = True
            if info.candidates:
                _learn_asset_name(db, entry, info.candidates[0].file_name)
            if info.published_at and entry.get("release_date") != info.published_at:
                entry["release_date"] = info.published_at
                db_dirty = True

        for side, _ in data["targets"]:
            results.append((side, mod_id, info, err))

    if inst_dirty:
        try:
            installed.save()
        except Exception as e:
            _log_op(cfg, f"保存已安装记录失败: {e}")
    if db_dirty:
        try:
            db.save()
        except Exception as e:
            _log_op(cfg, f"保存数据库失败: {e}")
    return results


def bindable_links(entry: dict) -> list:
    """可绑定为下载源的链接（GitHub 仓库页 / CurseForge 页面）。"""
    return [l for l in entry_links(entry)
            if "github.com" in l["url"] or "curseforge.com" in l["url"]]


def summarize_check(results: list, reg: dict) -> dict:
    """检查更新结果计数，按 mod 去重（双端不重复计）：
    {update, uptodate, unknown, manual, error}。

    同一 mod 多端结果不一致时取最有行动价值的状态：
    可更新 > 出错 > 无法判断 > 需手动 > 已最新。
    reg 为 build_registry 结果（判定"可更新"需要当前已装版本号）。
    """
    per_mod: dict = {}
    for side, mod_id, info, err in results:
        st = per_mod.setdefault(mod_id, set())
        if err:
            st.add("error")
        elif not info or not info.latest_version:
            st.add("manual")
        else:
            s = installed_status(reg.get(side, {}).get(mod_id) or {}, info)
            if s == 'local_newer' or (s == 'update' and not info.candidates):
                st.add('manual')
            else:
                st.add(s if s in ("update", "uptodate") else "unknown")
    counts = {"update": 0, "uptodate": 0, "unknown": 0, "manual": 0, "error": 0}
    for st in per_mod.values():
        for key in ("update", "error", "unknown", "manual", "uptodate"):
            if key in st:
                counts[key] += 1
                break
    return counts


def release_of_file(options, file_name) -> dict | None:
    """本地 jar 恰好是哪个发布的下载资产（按文件名，忽略 .disabled 与大小写）。"""
    if not file_name:
        return None
    name = file_name[:-9] if file_name.lower().endswith(".disabled") else file_name
    name = name.lower()
    for option in options or []:
        if any((c.file_name or "").lower() == name for c in (option.get("candidates") or [])):
            return option
    return None


def installed_status(state: dict, info) -> str:
    """单个已装文件相对上游最新发布的状态；本地文件就是该发布的资产时即为已最新。"""
    name = (state or {}).get("file_name") or ""
    name = (name[:-9] if name.lower().endswith(".disabled") else name).lower()
    if name and any((c.file_name or "").lower() == name for c in (info.candidates or [])):
        return "uptodate"
    return version_status((state or {}).get("version"), info.latest_version)


def version_status(current, latest) -> str:
    """区分可更新、已最新、本地更高与无法比较。"""
    if not current or not latest:
        return "unknown"
    try:
        comparison = compare(latest, current)
        return 'update' if comparison > 0 else 'local_newer' if comparison < 0 else 'uptodate'
    except VersionParseError:
        return "unknown"


# ---------- 安装 / 更新 ----------

@record("安装 MOD")
def install_mod(cfg, db, installed, mod_id: str, side: str, *,
                version: str = None, progress_cb=None, prefetched=None) -> dict:
    """安装 mod 到指定端别。version 指定时安装该版本（否则最新 GTNH 发布，含测试版）。

    prefetched: (options, err) 预取的版本列表——壳取完列表后传入，
    避免内部再 force 查询一遍（省配额，消除所选版本被二次查询的 TOCTOU）。

    返回结果 dict（action: installed/manual/skipped_incompatible/error）。
    """
    entry = db.get(mod_id)
    if not entry:
        return {"action": "error", "error": f"未知mod: {mod_id}"}
    mod_id = entry["id"]
    folder = cfg.mods_dir(side)
    if not folder or not folder.is_dir():
        return {"action": "error",
                "error": f"{SIDE_LABELS[side]}mods目录未设置或不存在，请先在设置中配置"}
    warn = _side_warning(entry, side)
    name = entry.get("name_en") or mod_id
    gtnh = (cfg.data.get("gtnh_version") or "").strip()
    if prefetched is not None:
        options, err = prefetched
    else:
        options, err = list_install_options(entry, cfg, db, force=True)
    if err:
        _log_op(cfg, f"{SIDE_LABELS[side]} 安装 {name} 失败: {err}")
        return {"action": "error", "error": f"查询版本列表失败: {err}"}
    if version is not None:
        opt = next((o for o in options if o["version"] == version), None)
        if not opt:
            _log_op(cfg, f"{SIDE_LABELS[side]} 安装 {name} 失败: 版本 {version} 不可用")
            return {"action": "error", "error": f"版本 {version} 不可用（列表可能已过期，请重试）"}
        if opt.get("target_status", "unknown") != "eligible":
            return {"action": "manual", "note": opt.get("target_reason") or "游戏平台需确认",
                    "entry": entry, "warning": warn}
        if opt.get('asset_ambiguous'):
            return {"action": "manual", "note": "同一发布有多个下载资产，请先选择具体 jar",
                    "entry": entry, "warning": warn}
        if not opt["candidates"]:
            return {"action": "manual", "note": f"版本 {version} 无自动下载资产，需手动下载",
                    "entry": entry, "warning": warn}
        cand = opt["candidates"][0]
        info = UpdateInfo(opt["version"], opt["candidates"], opt["body"],
                          utils.now_str(), f"已选版本 {version}",
                          opt.get("published_at"))
    else:
        if not options:
            if prefetched is not None:
                # 预取列表已确认无版本，不再 force 重查（省配额）
                return {"action": "manual", "note": "该mod无自动下载渠道",
                        "entry": entry, "warning": warn}
            # 无任何版本：取源的说明（手动源/CurseForge 的引导文案）
            try:
                info0 = Source.from_entry(entry, cfg).check(None, force=True)
            except Exception:
                info0 = None
            note = (info0.note if info0 and info0.note else "") or "该mod无自动下载渠道"
            return {"action": "manual", "note": note, "entry": entry, "warning": warn}
        chosen, note = _pick_default_option(options)
        if chosen is None:
            return {"action": "manual", "note": note, "entry": entry, "warning": warn}
        if not chosen["candidates"]:
            return {"action": "manual", "note": note or "该mod无自动下载渠道",
                    "entry": entry, "warning": warn}
        cand = chosen["candidates"][0]
        info = UpdateInfo(chosen["version"], chosen["candidates"], chosen["body"],
                          utils.now_str(), note, chosen.get("published_at"))
    old = find_installed_file(cfg, db, side, mod_id)
    try:
        dest, unremoved = downloader.update_with_backup(
            cand, folder, cfg.backup_dir / side / mod_id,
            old_file=old.path if old else None, backup_keep=cfg.backup_keep,
            progress_cb=progress_cb, proxy=cfg.proxy, dl_cache_dir=cfg.cache_dir)
    except downloader.FileBusyError as e:
        _log_op(cfg, f"{SIDE_LABELS[side]} 安装 {entry.get('name_en') or mod_id} 失败: {e}")
        return {"action": "error", "error": str(e)}
    except Exception as e:
        _log_op(cfg, f"{SIDE_LABELS[side]} 安装 {entry.get('name_en') or mod_id} 失败: {e}")
        return {"action": "error", "error": f"下载/安装失败: {e}"}
    ver = split_mc_mod_version(dest.stem)[2] or info.latest_version or "?"
    cands = [c.file_name for c in (info.candidates or []) if getattr(c, "file_name", None)]
    installed.set(side, mod_id, file_name=dest.name, parsed_version=ver,
                  install_date=utils.now_str(), updated_at=utils.now_str(),
                  last_remote_version=info.latest_version, last_remote_assets=cands,
                  last_checked=utils.now_str())
    _learn_asset_name(db, entry, dest.name)
    _log_op(cfg, f"{SIDE_LABELS[side]} 安装 {entry.get('name_en') or mod_id} {utils.vlabel(ver)}（{dest.name}）")
    leftover = _cleanup_extras(cfg, db, side, mod_id, dest, unremoved)
    result = {"action": "installed", "file": dest.name, "version": ver,
              "warning": warn, "note": info.note, "body": info.release_body}
    if leftover:
        result["leftover"] = leftover
    return result


def current_source_url(entry: dict) -> str:
    """条目当前绑定的下载源链接（github仓库页/curseforge页）；无则空串。

    返回绑定时的原始链接（urls["github"]，可能是 releases 等子路径），而非从
    owner/repo 重建的仓库根——否则绑定子路径后，"← 当前绑定"标记会对不上。
    旧数据 urls 里没有时回退到重建。
    """
    src = entry.get("source") or {}
    urls = entry.get("urls") or {}
    if entry.get("source_type") == "github":
        if urls.get("github"):
            return urls["github"]
        if src.get("owner"):
            return f"https://github.com/{src['owner']}/{src['repo']}"
        return ""
    if entry.get("source_type") == "curseforge":
        return urls.get("curseforge") or ""
    return ""


def confirm_gtnh_source(db, mod_id: str, confirmed: bool) -> dict:
    """仅显式确认的源接受缺少游戏平台标识的资产；不能覆盖明确冲突。"""
    entry = db.get(mod_id)
    if not entry or entry.get("source_type") not in ("github", "local_folder"):
        return {"action": "error", "error": "此源不支持游戏平台确认"}
    source = dict(entry.get("source") or {})
    source["target_profile"] = "gtnh" if confirmed else "unknown"
    db.update_entry(mod_id, {"source": source})
    return {"action": "confirmed"}


@record("绑定下载源")
def bind_source(db, mod_id: str, url: str) -> dict:
    """把某mod的下载源绑定到指定链接（GitHub仓库/CurseForge页面）。

    绑定记录 source_override 标记，刷新wiki数据后依然保留。
    返回 {action: bound/error, ...}。
    """
    entry = db.get(mod_id)
    if not entry:
        return {"action": "error", "error": f"未知mod: {mod_id}"}
    url = (url or "").strip().rstrip("/")
    fields = {"source_override": True, "urls": dict(entry.get("urls") or {})}
    if "github.com" in url:
        repo = wikimod.github_repo_from_url(url)
        if not repo:
            return {"action": "error", "error": "无法从该链接解析出 GitHub 仓库（owner/repo）"}
        old_src = entry.get("source") or {}
        # 重绑同一仓库时保留用户配置的 tag 过滤（如只取带 GTNH 的版本）
        tag_regex = (old_src.get("tag_regex") or ""
                     if old_src.get("owner") == repo[0] and old_src.get("repo") == repo[1]
                     else "")
        fields["source_type"] = "github"
        fields["source"] = {"owner": repo[0], "repo": repo[1], "asset_regex": "",
                            "exclude_regex": wikimod.DEFAULT_EXCLUDE_REGEX,
                            "tag_regex": tag_regex}
        if old_src.get("owner") == repo[0] and old_src.get("repo") == repo[1]:
            for key in ("target_profile", "asset_regex", "exclude_regex"):
                if key in old_src:
                    fields["source"][key] = old_src[key]
        fields["urls"]["github"] = url
    elif "curseforge.com" in url:
        fields["source_type"] = "curseforge"
        fields["source"] = {}
        fields["urls"]["curseforge"] = url
    else:
        return {"action": "error", "error": "仅支持绑定 GitHub 仓库或 CurseForge 页面链接"}
    # 绑定的链接始终进入链接列表（否则选择对话框里看不到/标不住当前绑定）
    fields["urls"]["links"] = list((entry.get("urls") or {}).get("links") or [])
    if not any(l.get("url", "").rstrip("/") == url for l in fields["urls"]["links"]):
        fields["urls"]["links"].append({"url": url, "label": fields["source_type"]})
    db.update_entry(mod_id, fields)
    entry = db.get(mod_id)
    utils.append_log(db.path.parent,
                     f"绑定下载源 {entry.get('name_en') or mod_id} → {url}")
    return {"action": "bound", "url": url, "source_type": fields["source_type"]}


def _learn_asset_name(db, entry: dict, file_name: str) -> None:
    """从下载资产文件名学习该mod的真实jar命名（存入aliases，供扫描匹配）。

    例如资产 "GTNHModify_CutCorners-v1.3.17+2.9.0-beta-1.jar"
    → 记住名字段 "GTNHModify_CutCorners"。
    """
    if not file_name:
        return
    stem = file_name[:-4] if file_name.lower().endswith(".jar") else file_name
    name, mc, ver = split_mc_mod_version(stem)
    if name and len(scanner.normalize_name(name)) >= scanner.MIN_FUZZY_LEN:
        db.add_alias(entry["id"], name)


def _touch_release_date(db, entry: dict, published_at) -> None:
    """把最新版发布时间缓存进条目（供「可添加MOD」按更新时间排序）。"""
    if not published_at or entry.get("release_date") == published_at:
        return
    entry["release_date"] = published_at
    db.save()


def _cleanup_extras(cfg, db, side: str, mod_id: str, dest: Path,
                    failed: list = None) -> list:
    """新文件就位后，把同mod的其他jar备份并移除（防双jar冲突）。

    failed 传入已知未能移除的文件名（重试成功的会从中移除）。
    返回最终未能移除的文件名列表（文件被占用等）。
    """
    failed = list(failed or [])
    for extra in find_installed_files(cfg, db, side, mod_id):
        if extra.path.resolve() == dest.resolve():
            continue
        if extra.match_quality != 'exact' and extra.file_name not in failed:
            continue  # 名称前缀/缩写只是推测，不能据此自动移走另一份 jar。
        if extra.path.is_symlink() or extra.path.resolve().parent != dest.parent.resolve():
            continue
        if backup_and_remove_extra(cfg, db, side, mod_id, extra):
            if extra.file_name in failed:
                failed.remove(extra.file_name)
        elif extra.file_name not in failed:
            failed.append(extra.file_name)
    return failed


@record("更新 MOD")
def update_mod(cfg, db, installed, mod_id: str, side: str, *,
               version: str = None, progress_cb=None, prefetched=None) -> dict:
    """更新已安装 mod。version 指定时更新到该版本（否则最新 GTNH 发布，含测试版）。

    prefetched: (options, err) 预取的版本列表——update_all 逐mod复用一次查询，
    双端不再各查一遍。返回结果 dict（action: updated/uptodate/manual/
    skipped_incompatible/error）。
    """
    entry = db.get(mod_id)
    if not entry:
        return {"action": "error", "error": f"未知mod: {mod_id}"}
    mod_id = entry["id"]
    warn = _side_warning(entry, side)
    folder = cfg.mods_dir(side)
    if not folder or not folder.is_dir():
        return {"action": "error",
                "error": f"{SIDE_LABELS[side]}mods目录未设置或不存在"}
    old = find_installed_file(cfg, db, side, mod_id)
    if not old:
        return {"action": "error", "error": f"{SIDE_LABELS[side]}未找到已安装文件"}
    if not old.enabled or installed.merged_record(side, db.entry_ids(mod_id)).get("locked"):
        return {"action": "manual", "note": "该端 MOD 已禁用或锁定，请先启用并解锁再更新",
                "entry": entry}
    gtnh = (cfg.data.get("gtnh_version") or "").strip()
    if prefetched is not None:
        options, err = prefetched
    else:
        options, err = list_install_options(entry, cfg, db, force=True)
    if err:
        _log_op(cfg, f"{SIDE_LABELS[side]} 更新 {entry.get('name_en') or mod_id} 失败: {err}")
        return {"action": "error", "error": f"查询版本列表失败: {err}", "warning": warn}
    if version is not None:
        if old.version and version == old.version:
            return {"action": "uptodate", "version": old.version, "note": "已是指定版本"}
        opt = next((o for o in options if o["version"] == version), None)
        if not opt:
            _log_op(cfg, f"{SIDE_LABELS[side]} 更新 {entry.get('name_en') or mod_id} 失败: 版本 {version} 不可用")
            return {"action": "error", "error": f"版本 {version} 不可用（列表可能已过期，请重试）",
                    "warning": warn}
        if opt.get("target_status", "unknown") != "eligible":
            return {"action": "manual", "note": opt.get("target_reason") or "游戏平台需确认",
                    "entry": entry, "warning": warn}
        if not opt["candidates"]:
            return {"action": "manual", "note": f"版本 {version} 无自动下载资产，需手动下载",
                    "entry": entry, "warning": warn}
        if opt.get('asset_ambiguous'):
            return {"action": "manual", "note": "同一发布有多个下载资产，请先选择具体 jar",
                    "entry": entry, "warning": warn}
        info = UpdateInfo(opt["version"], opt["candidates"], opt["body"],
                          utils.now_str(), f"已选版本 {version}",
                          opt.get("published_at"))
    else:
        if not options:
            if prefetched is not None:
                # 预取列表已确认无版本，不再 force 重查（省配额）
                return {"action": "manual", "note": "该mod无自动下载渠道",
                        "entry": entry, "warning": warn}
            try:
                info0 = Source.from_entry(entry, cfg).check(None, force=True)
            except Exception:
                info0 = None
            note = (info0.note if info0 and info0.note else "") or "该mod无自动下载渠道"
            return {"action": "manual", "note": note, "entry": entry, "warning": warn}
        latest = options[0]
        chosen, note = _pick_default_option(options, old_version=old.version)
        if chosen is None:
            return {"action": "manual", "note": note, "entry": entry, "warning": warn}
        old_norm = _norm_asset_name(old.file_name)
        if old_norm and any(_norm_asset_name(getattr(c, "file_name", "")) == old_norm for c in (chosen.get("candidates") or [])):
            return {"action": "uptodate", "version": old.version or chosen["version"],
                    "note": "已是最新 GTNH 发布"}
        if not old.version:
            return {"action": "manual", "note": "已安装版本未知，无法比较版本，请手动选择目标版本",
                    "entry": entry, "warning": warn}
        if old.version:
            try:
                comparison = compare(chosen["version"], old.version)
                if comparison < 0:
                    return {"action": "manual", "note": "最新发布的版本号低于已安装版本，需手动确认降级",
                            "entry": entry, "warning": warn}
                if comparison == 0:
                    return {"action": "uptodate", "version": old.version,
                            "note": "已是最新 GTNH 发布"}
            except VersionParseError:
                # 版本格式无法比较（如 dev-build 类 tag）：不盲目重装，交用户判断
                return {"action": "manual",
                        "note": (f"版本格式无法比较（已装 {old.version}，最新 "
                                 f"{latest['version']}），请手动判断"),
                        "entry": entry, "warning": warn}
        if not chosen["candidates"]:
            return {"action": "manual", "note": note or "该版本无自动下载资产，需手动下载",
                    "entry": entry, "warning": warn}
        info = UpdateInfo(chosen["version"], chosen["candidates"], chosen["body"],
                          utils.now_str(), note, chosen.get("published_at"))
    cand = info.candidates[0]
    try:
        dest, unremoved = downloader.update_with_backup(
            cand, folder, cfg.backup_dir / side / mod_id,
            old_file=old.path, backup_keep=cfg.backup_keep,
            progress_cb=progress_cb, proxy=cfg.proxy, dl_cache_dir=cfg.cache_dir)
    except downloader.FileBusyError as e:
        _log_op(cfg, f"{SIDE_LABELS[side]} 更新 {entry.get('name_en') or mod_id} 失败: {e}")
        return {"action": "error", "error": str(e)}
    except Exception as e:
        _log_op(cfg, f"{SIDE_LABELS[side]} 更新 {entry.get('name_en') or mod_id} 失败: {e}")
        return {"action": "error", "error": f"下载/更新失败: {e}", "warning": warn}
    ver = split_mc_mod_version(dest.stem)[2] or info.latest_version or "?"
    cands = [c.file_name for c in (info.candidates or []) if getattr(c, "file_name", None)]
    installed.set(side, mod_id, file_name=dest.name, parsed_version=ver,
                  updated_at=utils.now_str(),
                  last_remote_version=info.latest_version, last_remote_assets=cands,
                  last_checked=utils.now_str())
    _learn_asset_name(db, entry, dest.name)
    _log_op(cfg, f"{SIDE_LABELS[side]} 更新 {entry.get('name_en') or mod_id}: "
                 f"{utils.vlabel(old.version or '?')} → {utils.vlabel(ver)}（{dest.name}）")
    leftover = _cleanup_extras(cfg, db, side, mod_id, dest, unremoved)
    result = {"action": "updated", "from": old.version or "?", "to": ver,
              "file": dest.name, "note": info.note, "body": info.release_body,
              "warning": warn}
    if leftover:
        result["leftover"] = leftover
    return result


@record("批量更新 MOD", emit="if_empty")
def update_all(cfg, db, installed, *, sides=SIDES, progress_cb=None,
               registry=None) -> list:
    """逐mod更新所有可更新的 mod；单个失败不中断。返回结果列表。

    每个 mod 只查询一次最新版（双端复用同一份版本列表，请求量减半），
    progress_cb(done, total, name) 按 mod 计数（双端不重复计数）。
    registry 可传入已构建好的 build_registry 结果，避免重复扫描磁盘。
    """
    reg = registry if registry is not None else build_registry(cfg, db, installed)
    order: list = []  # [mod_id, name, [sides]]——跨端去重，保持端别顺序
    for side in sides:
        for mod_id, st in reg.get(side, {}).items():
            if not st["enabled"] or st["locked"]:
                continue
            hit = next((x for x in order if x[0] == mod_id), None)
            if hit is None:
                order.append([mod_id, st["name_en"], [side]])
            else:
                hit[2].append(side)
    results = []
    total = len(order)
    for done, (mod_id, name, mod_sides) in enumerate(order, 1):
        if progress_cb:
            progress_cb(done, total, name)
        options, err = list_install_options(db.get(mod_id) or {}, cfg, db, force=True)
        for side in mod_sides:
            try:
                r = update_mod(cfg, db, installed, mod_id, side, prefetched=(options, err))
            except Exception as e:  # 单个失败不中断
                r = {"action": "error", "error": str(e)}
            r["side"], r["mod_id"], r["name"] = side, mod_id, name
            results.append(r)
    return results


# ---------- 启用/禁用 / 锁定 ----------

def _toggle_path(path: Path, enable: bool) -> Path:
    name = path.name
    if enable and name.lower().endswith(".jar.disabled"):
        return path.with_name(name[:-len(".disabled")])
    if not enable and name.lower().endswith(".jar"):
        return path.with_name(name + ".disabled")
    return path


@record("切换启用状态")
def set_enabled(cfg, db, installed, mod_id: str, side: str, enabled: bool) -> dict:
    """启用/禁用（.jar ↔ .jar.disabled 重命名）。两端独立。"""
    f = find_installed_file(cfg, db, side, mod_id)
    if not f:
        return {"action": "error", "error": f"{SIDE_LABELS[side]}未找到该mod的文件"}
    if f.enabled == enabled:
        return {"action": "unchanged", "file": f.file_name}
    new_path = _toggle_path(f.path, enabled)
    try:
        os.rename(f.path, new_path)
    except PermissionError:
        return {"action": "error", "error": f"文件被占用，请先关闭游戏/服务端: {f.file_name}"}
    installed.set(side, mod_id, file_name=new_path.name, enabled=enabled)
    entry = db.get(mod_id) or {}
    name = entry.get("name_en") or mod_id
    _log_op(cfg, f"{SIDE_LABELS[side]} {'启用' if enabled else '禁用'} {name}（{new_path.name}）")
    return {"action": "enabled" if enabled else "disabled", "file": new_path.name}


@record("切换更新锁定")
def set_lock(installed, mod_id: str, side: str, locked: bool) -> None:
    """直接设置某端别锁定状态。"""
    installed.set(side, mod_id, locked=locked)


@record("排除受管内容", emit="if_empty")
def exclude_installed(cfg, db, installed, mod_id: str) -> list:
    """把已安装 mod 从受管列表剔除（其 jar 文件名加入忽略列表，两端都剔除）。

    可随时在「恢复已排除文件」中恢复显示。返回被剔除的文件名列表。
    """
    names = []
    for side in SIDES:
        for f in find_installed_files(cfg, db, side, mod_id):
            ignore_unmanaged(cfg, f.file_name)
            installed.remove(side, mod_id)
            names.append(f.file_name)
    entry = db.get(mod_id) or {}
    _log_op(cfg, f"从列表剔除 {entry.get('name_en') or mod_id}: {', '.join(names) or '无文件'}")
    return names


# ---------- 删除 ----------

@record("移除 MOD 至备份")
def delete_mod(cfg, db, installed, mod_id: str, *, sides: tuple = SIDES) -> dict:
    """删除mod：jar 移入备份目录并加 .deleted 后缀（可恢复），不直接物理删除。

    返回 {action: deleted/error, deleted: [...], error: str}。
    """
    entry = db.get(mod_id) or {}
    name = entry.get("name_en") or mod_id
    deleted, errors = [], []
    for side in sides:
        side_err = len(errors)  # 本端别处理前的错误数（错误跨端共享时判定会误伤）
        files = find_installed_files(cfg, db, side, mod_id)
        if not files:
            continue
        for f in files:
            dest_dir = cfg.backup_dir / side / mod_id
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = downloader._unique_backup_path(dest_dir, f.file_name + ".deleted")
            try:
                shutil.move(str(f.path), str(dest))
                deleted.append(f"{SIDE_LABELS[side]}: {f.file_name}")
                _log_op(cfg, f"{SIDE_LABELS[side]} 删除 {name}（{f.file_name} → 备份目录 .deleted）")
            except PermissionError:
                errors.append(f"{SIDE_LABELS[side]} 文件被占用，请先关闭游戏/服务端: {f.file_name}")
            except OSError as e:
                errors.append(f"{SIDE_LABELS[side]} 删除失败: {e}")
        if len(errors) == side_err:
            installed.remove(side, mod_id)
    if not deleted and not errors:
        return {"action": "error", "error": "未找到该mod的文件"}
    return {"action": "deleted" if deleted else "error",
            "deleted": deleted, "error": "；".join(errors)}


# ---------- 备份 ----------

def prune_all_backups(cfg) -> int:
    """按每mod保留数清理存量超限备份（含 .deleted），返回删除的文件数。

    修复前的 prune 按新文件名匹配旧备份，永远清不到，备份目录会无限
    增长；启动时调用一次把历史积压清掉（超出保留数的旧备份被删除）。
    """
    base = cfg.backup_dir
    if not base.is_dir():
        return 0
    removed = 0
    for side in SIDES:
        side_dir = base / side
        if not side_dir.is_dir():
            continue
        for mod_dir in side_dir.iterdir():
            if mod_dir.is_dir():
                removed += downloader.prune_backups(mod_dir, cfg.backup_keep)
    if removed:
        _log_op(cfg, f"按每mod保留数 {cfg.backup_keep} 清理存量备份：删除 {removed} 个文件")
    return removed


def list_backups(cfg) -> dict:
    """列出备份：{side: {mod_id: [Path,...]}}（每个 mod 内最新在前）。"""
    out = {}
    base = cfg.backup_dir
    if not base.is_dir():
        return out
    for side in SIDES:
        side_dir = base / side
        if not side_dir.is_dir():
            continue
        for mod_dir in sorted(side_dir.iterdir()):
            if not mod_dir.is_dir():
                continue
            # backup_files 已按 mtime 排序并对消失的文件容错
            files = list(reversed(downloader.backup_files(mod_dir)))
            if files:
                out.setdefault(side, {})[mod_dir.name] = files
    return out


@record("恢复文件备份")
def restore_backup(cfg, db, installed, side: str, backup_path: Path) -> dict:
    """恢复某个备份 jar 到 mods 目录（当前文件先另存备份）。"""
    folder = cfg.mods_dir(side)
    if not folder or not folder.is_dir():
        return {"action": "error", "error": f"{SIDE_LABELS[side]}mods目录未设置或不存在"}
    mod_id = backup_path.parent.name
    entry = db.get(mod_id)
    if entry:
        mod_id = entry["id"]
    name = re.sub(r"^\d{8}_\d{6}(?:_\d+)?_", "", backup_path.name)  # 时间戳[_序号]_原文件名
    if name.endswith(".deleted"):
        name = name[:-len(".deleted")]  # 删除操作移入的备份，恢复时还原原名
    old = find_installed_file(cfg, db, side, mod_id)
    cand = sources.DownloadCandidate(str(backup_path), name)
    try:
        dest, unremoved = downloader.update_with_backup(
            cand, folder, cfg.backup_dir / side / mod_id,
            old_file=old.path if old else None, backup_keep=cfg.backup_keep,
            dl_cache_dir=cfg.cache_dir, allow_disabled=True)
    except downloader.FileBusyError as e:
        return {"action": "error", "error": str(e)}
    except Exception as e:
        return {"action": "error", "error": f"恢复失败: {e}"}
    stem = dest.name[:-13] if dest.name.lower().endswith('.jar.disabled') else dest.stem
    ver = split_mc_mod_version(stem)[2] or ""
    installed.set(side, mod_id, file_name=dest.name, parsed_version=ver,
                  enabled=not dest.name.lower().endswith(".disabled"),
                  updated_at=utils.now_str())
    entry = db.get(mod_id) or {}
    _log_op(cfg, f"{SIDE_LABELS[side]} 恢复备份 {entry.get('name_en') or mod_id} → {dest.name}")
    result = {"action": "restored", "file": dest.name}
    # 回滚后同样清理旧版本残留（占用失败会报告，防静默双jar）
    leftover = _cleanup_extras(cfg, db, side, mod_id, dest, unremoved)
    if leftover:
        result["leftover"] = leftover
    return result


@record("回滚 MOD", emit="if_empty")
def rollback_mod(cfg, db, installed, mod_id: str, *, sides: tuple = SIDES) -> list:
    """一键回滚到更新前版本，双端版本保持一致。

    取所有端别备份中最新的一份作为目标版本，在已安装该mod的每个端别上恢复
    同一份备份（本端无该备份时直接复用），保证双端同版本。
    返回 [{side, action(restored/nobackup/error), ...}]。
    """
    # 最新备份取文件创建时间：同秒内多次备份时，文件名字典序
    # （_1_ 序号 < 字母）不能反映先后；copy2 保留源 mtime 也不可用
    def backup_key(p):
        try:
            return (p.stat().st_ctime_ns, p.name)
        except OSError:
            return (0, p.name)

    entry = db.get(mod_id)
    if entry:
        mod_id = entry["id"]
    all_jars = []
    for side in sides:
        for previous_id in db.entry_ids(mod_id):
            bak_dir = cfg.backup_dir / side / previous_id
            if bak_dir.is_dir():
                # 旧 ID 目录中的备份仍可回滚，无需移动历史备份文件。
                all_jars += [p for p in downloader.backup_files(bak_dir)
                             if p.is_file() and not p.name.endswith(".deleted")]
    if not all_jars:
        return [{"side": side, "action": "nobackup"} for side in sides]
    src = max(all_jars, key=backup_key)
    results = []
    import tempfile
    # 首端恢复会触发备份轮换；先留独立副本，不能让次端依赖可能被轮换掉的文件。
    with tempfile.TemporaryDirectory(prefix='gtnh_rollback_') as work:
        snapshot = Path(work) / mod_id / src.name
        snapshot.parent.mkdir()
        shutil.copy2(src, snapshot)
        for side in sides:
            if not find_installed_file(cfg, db, side, mod_id):
                continue
            r = restore_backup(cfg, db, installed, side, snapshot)
            r["side"], r["backup_file"] = side, src.name
            results.append(r)
    return results


# ---------- 未受管 ----------

@record("登记受管 MOD")
def register_unmanaged(cfg, db, side: str, file_name: str, *,
                       name_cn: str = "", side_override: str = "both",
                       source_type: str = "manual", source: dict = None) -> str:
    """把未受管 jar 注册为自定义条目（默认 manual 无上游源）。返回新 mod_id。"""
    name_part, mc, ver = split_mc_mod_version(file_name[:-4])
    entry = {
        "name_en": name_part or file_name,
        "name_cn": name_cn,
        "side": side_override,
        "source_type": source_type,
        "source": source or {},
        "category": "自定义",
    }
    eid = db.add_custom(entry)
    if name_part:
        db.add_alias(eid, name_part)
    _log_op(cfg, f"注册未受管文件 {file_name} 为自定义mod {eid}")
    return eid


@record("关联受管 MOD")
def associate_unmanaged(db, mod_id: str, alias: str) -> None:
    """把未匹配的 jar 文件名前缀关联到已有条目（记住映射）。"""
    db.add_alias(mod_id, alias)


@record("排除文件")
def ignore_unmanaged(cfg, file_name: str) -> None:
    """忽略某个未受管文件（不再提示），并用新文件名替换同模组的旧版本忽略项。"""
    ignored = list(cfg.data.get("ignored_files") or [])
    key = scanner.ignored_file_key(file_name)
    if key:
        ignored = [n for n in ignored if scanner.ignored_file_key(n) != key]
    if file_name not in ignored:
        ignored.append(file_name)
    cfg.data["ignored_files"] = ignored
    cfg.save()


@record("恢复排除文件")
def unignore(cfg, file_name: str) -> None:
    """恢复显示被忽略的文件，并同时清理共享同一模组名的历史旧版本忽略项。"""
    ignored = list(cfg.data.get("ignored_files") or [])
    key = scanner.ignored_file_key(file_name)
    new_ignored = [
        n for n in ignored
        if n != file_name and not (key and scanner.ignored_file_key(n) == key)
    ]
    if len(new_ignored) != len(ignored):
        cfg.data["ignored_files"] = new_ignored
        cfg.save()


def build_update_plan(cfg, db, installed, *, target_mod_ids=None, sides=SIDES,
                      progress_cb=None, registry=None) -> list:
    """构建更新计划：扫描各端并并发获取目标版本，生成结构化计划列表供用户确认。

    返回 [plan_item]:
      {
        "mod_id": str,
        "name": str,
        "sides": [str],
        "current_version": str,
        "target_version": str | None,
        "prerelease": bool,
        "action": "update" | "uptodate" | "manual" | "manual_downgrade" | "error",
        "note": str,
        "prefetched": (options, err),
        "options": list,
      }
    """
    import concurrent.futures

    reg = registry if registry is not None else build_registry(cfg, db, installed)
    order = []  # [mod_id, name, [sides], cur_version]
    for side in sides:
        for mod_id, st in reg.get(side, {}).items():
            if target_mod_ids is not None and mod_id not in target_mod_ids:
                continue
            if not st["enabled"] or st["locked"]:
                continue
            hit = next((x for x in order if x[0] == mod_id), None)
            if hit is None:
                order.append([mod_id, st["name_en"], [side], st.get("version") or "未知"])
            else:
                hit[2].append(side)

    if not order:
        return []

    def _query_item(item):
        mod_id, name, mod_sides, cur_ver = item
        entry = db.get(mod_id) or {}
        try:
            options, err = list_install_options(entry, cfg, force=True)
        except Exception as exc:
            options, err = [], str(exc)
        return mod_id, name, mod_sides, cur_ver, options, err

    max_workers = min(4, max(1, len(order)))
    raw_results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(_query_item, item): item[0] for item in order}
        done_count = 0
        for future in concurrent.futures.as_completed(futures):
            mid, name, mod_sides, cur_ver, options, err = future.result()
            raw_results[mid] = (name, mod_sides, cur_ver, options, err)
            done_count += 1
            if progress_cb:
                progress_cb(done_count, len(order), name)

    plan = []
    for mod_id, name, mod_sides, _ in order:
        name, mod_sides, cur_ver, options, err = raw_results[mod_id]
        entry = db.get(mod_id) or {}
        if options:
            for option in options:
                if option.get("candidates"):
                    _learn_asset_name(db, entry, option["candidates"][0].file_name)
                    break
            _touch_release_date(db, entry, options[0].get("published_at"))
        if err:
            plan.append({
                "mod_id": mod_id,
                "name": name,
                "sides": mod_sides,
                "current_version": cur_ver,
                "target_version": None,
                "prerelease": False,
                "action": "error",
                "note": f"查询失败: {err}",
                "prefetched": (options, err),
                "options": [],
            })
            continue

        if not options:
            unbound = entry.get("source_type") in (None, "", "manual")
            plan.append({
                "mod_id": mod_id,
                "name": name,
                "sides": mod_sides,
                "current_version": cur_ver,
                "target_version": None,
                "prerelease": False,
                "action": "manual",
                # 未绑定与「有来源但需人工处理」分开显示，前者给出可操作的提示
                "no_source": unbound,
                "note": ("未绑定下载源，可在详情或「自定义源」页设置 GitHub 等来源" if unbound
                         else "该 mod 无自动下载渠道"),
                "prefetched": (options, err),
                "options": [],
            })
            continue

        chosen, note = _pick_default_option(options, old_version=cur_ver)
        if chosen is None:
            plan.append({
                "mod_id": mod_id,
                "name": name,
                "sides": mod_sides,
                "current_version": cur_ver,
                "target_version": options[0]["version"],
                "prerelease": options[0].get("prerelease", False),
                "action": "manual",
                "note": note or "无可用目标版本",
                "prefetched": (options, err),
                "options": options,
            })
            continue

        # 两端可能版本不同，分别比较后按结果分组，不能用首端的版本代替另一端。
        groups = {}
        for side in mod_sides:
            current = reg[side][mod_id].get("version") or "未知"
            # 本地文件就是某个发布的下载资产时，以该发布的版本为准：
            # programmablehatches-0.2.0p30.jar 属于 v0.2.0p30-beta，不是「本地更新」
            released = release_of_file(options, reg[side][mod_id].get("file_name"))
            compared = released["version"] if released else current
            action, side_note = "update", note
            try:
                comp = compare(chosen["version"], compared)
                if comp == 0:
                    action, side_note = "uptodate", "已是最新 GTNH 发布"
                elif comp < 0:
                    action, side_note = "manual_downgrade", "发布版本低于当前已安装版本，需手动确认"
            except VersionParseError:
                action, side_note = "manual", f"无法比较版本（已装 {current}，目标 {chosen['version']}），请手动选择"
            if action == "update" and not chosen.get("candidates"):
                # 只有需要下载时才要求资产；已是最新不因新发布缺 jar 变成「需手动处理」
                action = "manual"
                side_note = "该版本无自动下载资产，需手动下载"
            key = (action, side_note, current)
            groups.setdefault(key, []).append(side)
        for (action, side_note, current), group_sides in groups.items():
            plan.append({
            "mod_id": mod_id,
            "name": name,
            "sides": group_sides,
            "current_version": current,
            "target_version": chosen["version"],
            "prerelease": bool(chosen.get("prerelease")),
            "action": action,
            "note": side_note or ("可更新" if action == "update" else "需手动处理"),
            "prefetched": (options, err),
            "options": options,
        })
    return plan
