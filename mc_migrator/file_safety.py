import errno
import hashlib
import os
import re
import shutil
import tempfile
from pathlib import PurePosixPath, PureWindowsPath
from urllib.parse import unquote, urlparse

_ILLEGAL_CHARS = set('<>:"/\\|?*')
_WIN_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_MAX_FILENAME_LEN = 255


def _is_junction(path):
    fn = getattr(os.path, "isjunction", None)
    if fn is None:
        return False
    try:
        return bool(fn(path))
    except OSError:
        return False


def filename_from_url(url):
    if not url or not isinstance(url, str):
        return None
    parsed = urlparse(url)
    path = parsed.path or ""
    if not path or path.endswith("/"):
        return None
    seg = path.rsplit("/", 1)[-1]
    if not seg:
        return None
    return unquote(seg)


def validate_download_filename(filename):
    if not isinstance(filename, str) or not filename:
        return None, "非法下载文件名：文件名为空"
    if len(filename) > _MAX_FILENAME_LEN:
        return None, "非法下载文件名：文件名过长"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in filename):
        return None, "非法下载文件名：包含控制字符 (%r)" % (filename,)
    if filename != filename.strip() or filename.endswith("."):
        return None, "非法下载文件名：首尾含空白或尾部句点 (%r)" % (filename,)
    if "/" in filename or "\\" in filename:
        return None, "非法下载文件名：包含路径分隔符 (%r)" % (filename,)
    if any(ch in _ILLEGAL_CHARS for ch in filename):
        return None, "非法下载文件名：包含非法字符 (%r)" % (filename,)
    if filename in (".", ".."):
        return None, "非法下载文件名：相对目录名 (%r)" % (filename,)

    p_posix = PurePosixPath(filename)
    p_win = PureWindowsPath(filename)
    if (p_posix.is_absolute() or p_win.is_absolute()
            or p_win.drive or p_win.root or p_posix.root
            or p_posix.parts != (filename,) or p_win.parts != (filename,)):
        return None, "非法下载文件名：包含非法路径成分 (%r)" % (filename,)

    stem_upper = filename.split(".", 1)[0].upper()
    if stem_upper in _WIN_RESERVED_NAMES:
        return None, "非法下载文件名：系统保留设备名 (%r)" % (filename,)

    return filename, None


def resolve_safe_dest_path(dest_dir, filename):
    safe_name, err = validate_download_filename(filename)
    if err:
        return None, err
    if not dest_dir or not isinstance(dest_dir, str):
        return None, "目标目录无效"
    if not os.path.isdir(dest_dir):
        return None, "目标目录不存在或不是目录: %s" % dest_dir

    real_base = os.path.realpath(dest_dir)
    if not os.path.isdir(real_base):
        return None, "目标目录不可访问: %s" % dest_dir

    raw_candidate = os.path.join(dest_dir, safe_name)
    candidate = os.path.join(real_base, safe_name)
    if (os.path.islink(raw_candidate) or os.path.islink(candidate)
            or _is_junction(raw_candidate) or _is_junction(candidate)):
        return None, "目标路径为符号链接或联接点，拒绝写入: %s" % safe_name

    real_target = os.path.realpath(candidate)
    try:
        common = os.path.commonpath([real_base, real_target])
    except ValueError:
        return None, "目标路径超出允许目录范围: %s" % safe_name

    norm_base = os.path.normcase(real_base)
    norm_common = os.path.normcase(common)
    norm_target = os.path.normcase(real_target)
    norm_parent = os.path.normcase(os.path.dirname(real_target))

    if norm_common != norm_base or norm_parent != norm_base or norm_target == norm_base:
        return None, "目标路径超出目标目录边界: %s" % safe_name

    if os.path.isdir(real_target):
        return None, "目标路径已存在同名目录，拒绝覆盖: %s" % safe_name
    if os.path.lexists(real_target) and not os.path.isfile(real_target):
        return None, "目标路径为非常规文件，拒绝覆盖: %s" % safe_name

    return real_target, None


def is_same_dir(dir_a, dir_b):
    if not dir_a or not dir_b:
        return False
    try:
        return (os.path.normcase(os.path.realpath(dir_a))
                == os.path.normcase(os.path.realpath(dir_b)))
    except OSError:
        return False


def _pick_non_colliding_name(dest_dir, safe_name, reserved_names):
    if reserved_names is None:
        return safe_name, None
    if os.path.normcase(safe_name) not in reserved_names:
        return safe_name, None
    stem, ext = os.path.splitext(safe_name)
    for idx in range(2, 10000):
        suffix = "_%d" % idx
        max_stem = _MAX_FILENAME_LEN - len(suffix) - len(ext)
        if max_stem <= 0:
            return None, "无法为同名冲突文件生成合法文件名: %s" % safe_name
        cand = stem[:max_stem] + suffix + ext
        _, err = validate_download_filename(cand)
        if err:
            continue
        if os.path.normcase(cand) in reserved_names:
            continue
        cand_path = os.path.join(dest_dir, cand)
        if os.path.lexists(cand_path):
            continue
        return cand, None
    return None, "同名文件冲突过多，无法分配目标文件名: %s" % safe_name


def _is_exdev(exc):
    return exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == 17


def install_file_atomic(src_path, dest_dir, filename=None, reserved_names=None, keep_src=False):
    if not src_path or not os.path.isfile(src_path) or os.path.islink(src_path):
        return None, "待安装临时文件不存在或无效"

    target_name = filename if filename is not None else os.path.basename(src_path)
    safe_name, err = validate_download_filename(target_name)
    if err:
        return None, err

    final_name, err = _pick_non_colliding_name(dest_dir, safe_name, reserved_names)
    if err:
        return None, err

    dest_path, err = resolve_safe_dest_path(dest_dir, final_name)
    if err:
        return None, err

    real_src = os.path.realpath(src_path)
    if os.path.normcase(real_src) == os.path.normcase(dest_path):
        if reserved_names is not None:
            reserved_names.add(os.path.normcase(final_name))
        return dest_path, None

    real_base = os.path.dirname(dest_path)

    if not keep_src:
        try:
            if os.path.islink(dest_path) or _is_junction(dest_path):
                return None, "目标路径为符号链接或联接点，拒绝写入: %s" % final_name
            os.replace(src_path, dest_path)
            if reserved_names is not None:
                reserved_names.add(os.path.normcase(final_name))
            return dest_path, None
        except OSError as e:
            if not _is_exdev(e):
                return None, "安装文件失败: %s" % e

    stage_path = None
    try:
        fd, stage_path = tempfile.mkstemp(prefix=".mcmm_stage_", suffix=".tmp", dir=real_base)
        try:
            with os.fdopen(fd, "wb") as dst_fp, open(src_path, "rb") as src_fp:
                shutil.copyfileobj(src_fp, dst_fp, length=1 << 16)
                dst_fp.flush()
                try:
                    os.fsync(dst_fp.fileno())
                except OSError:
                    pass
        except Exception:
            raise
        if os.path.islink(dest_path) or _is_junction(dest_path):
            return None, "目标路径为符号链接或联接点，拒绝写入: %s" % final_name
        os.replace(stage_path, dest_path)
        stage_path = None
        if not keep_src:
            try:
                os.remove(src_path)
            except OSError:
                pass
        if reserved_names is not None:
            reserved_names.add(os.path.normcase(final_name))
        return dest_path, None
    except OSError as e:
        return None, "安装文件失败: %s" % e
    finally:
        if stage_path and os.path.lexists(stage_path):
            try:
                os.remove(stage_path)
            except OSError:
                pass

def file_sha1(path):
    h = hashlib.sha1()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _norm_gh_repo(meta):
    if not meta or not isinstance(meta, dict):
        return None
    contact = meta.get("contact")
    if not isinstance(contact, dict):
        return None
    for k in ("sources", "issues", "homepage"):
        m = re.search(r"github\.com/([^/?#]+)/([^/?#]+)", str(contact.get(k) or ""))
        if m:
            owner, name = m.group(1), m.group(2)
            if name.endswith(".git"):
                name = name[:-4]
            if owner and name and owner not in ("topics", "settings"):
                return ("%s/%s" % (owner, name)).lower()
    return None


def classify_existing_file(dest_path, src_path, *, incoming_project_id=None,
                           incoming_meta=None, allow_replace_path=None,
                           lookup_project_id=None, parse_jar=None,
                           authors_equal_fn=None):
    if allow_replace_path:
        try:
            if (os.path.normcase(os.path.realpath(allow_replace_path))
                    == os.path.normcase(os.path.realpath(dest_path))):
                return "same_project"
        except OSError:
            pass

    existing_meta = None
    if parse_jar is not None:
        try:
            existing_meta = parse_jar(dest_path)
        except Exception:
            existing_meta = None

    inc_meta = None
    if parse_jar is not None:
        try:
            inc_meta = parse_jar(src_path)
        except Exception:
            inc_meta = None
    if inc_meta is None:
        inc_meta = incoming_meta

    existing_pid = None
    if lookup_project_id is not None:
        try:
            existing_pid = lookup_project_id(dest_path)
        except Exception:
            existing_pid = None

    inc_pid = str(incoming_project_id) if incoming_project_id else None
    inc_modrinth_id = None
    if inc_pid:
        if inc_pid.startswith("modrinth:"):
            inc_modrinth_id = inc_pid[len("modrinth:"):]
        elif not inc_pid.startswith(("cf:", "curseforge:", "github:")):
            inc_modrinth_id = inc_pid

    if existing_pid and inc_pid:
        ex_mr_id = str(existing_pid)
        if ex_mr_id.startswith("modrinth:"):
            ex_mr_id = ex_mr_id[len("modrinth:"):]
        if inc_modrinth_id:
            return "same_project" if ex_mr_id == inc_modrinth_id else "different_project"
        # Existing file is a known Modrinth project, incoming is CurseForge/GitHub:
        # do NOT merge across platforms without reliable association evidence!
        return "different_project"

    if inc_pid and inc_pid.startswith("github:") and existing_meta and inc_meta:
        inc_repo = inc_pid[len("github:"):].strip().lower()
        ex_repo = _norm_gh_repo(existing_meta)
        ex_id = (existing_meta.get("id") or "").strip().lower()
        in_id = (inc_meta.get("id") or "").strip().lower()
        if ex_repo and inc_repo and ex_id and in_id:
            if ex_repo == inc_repo and ex_id == in_id:
                ex_auth = existing_meta.get("authors") or []
                in_auth = inc_meta.get("authors") or []
                if authors_equal_fn and ex_auth and in_auth and authors_equal_fn(ex_auth, in_auth):
                    return "same_project"
            elif ex_repo != inc_repo:
                return "different_project"

    if not existing_meta:
        return "unknown"

    ex_id = (existing_meta.get("id") or "").strip().lower()
    in_id = (inc_meta.get("id") or "").strip().lower() if inc_meta else ""

    if ex_id and in_id and ex_id != in_id:
        return "different_project"

    if ex_id and in_id and ex_id == in_id:
        ex_repo = _norm_gh_repo(existing_meta)
        in_repo = _norm_gh_repo(inc_meta)
        if ex_repo and in_repo and ex_repo != in_repo:
            return "different_project"
        ex_auth = existing_meta.get("authors") or []
        in_auth = inc_meta.get("authors") or []
        if authors_equal_fn and ex_auth and in_auth and not authors_equal_fn(ex_auth, in_auth):
            return "different_project"
        return "unknown"

    return "unknown"


def install_mod_file(src_path, dest_dir, filename=None, *,
                     incoming_project_id=None, incoming_meta=None,
                     reserved_names=None, allow_replace_path=None,
                     lookup_project_id=None, parse_jar=None,
                     authors_equal_fn=None, keep_src=False):
    if not src_path or not os.path.isfile(src_path) or os.path.islink(src_path):
        return None, "待安装临时文件不存在或无效", "failed"

    target_name = filename if filename is not None else os.path.basename(src_path)
    safe_name, err = validate_download_filename(target_name)
    if err:
        return None, err, "failed"

    dest_path, err = resolve_safe_dest_path(dest_dir, safe_name)
    if err:
        return None, err, "failed"

    if reserved_names is not None and os.path.normcase(safe_name) in reserved_names:
        new_name, err = _pick_non_colliding_name(dest_dir, safe_name, reserved_names)
        if err:
            return None, err, "failed"
        final_dest, err = install_file_atomic(
            src_path, dest_dir, new_name,
            reserved_names=reserved_names, keep_src=keep_src)
        if not final_dest:
            return None, err, "failed"
        return final_dest, None, "renamed"

    if not os.path.lexists(dest_path):
        final_dest, err = install_file_atomic(
            src_path, dest_dir, safe_name,
            reserved_names=reserved_names, keep_src=keep_src)
        if not final_dest:
            return None, err, "failed"
        return final_dest, None, "installed"

    try:
        src_hash = file_sha1(src_path)
        dst_hash = file_sha1(dest_path)
    except OSError as e:
        return None, "无法读取已有文件进行比对: %s" % e, "failed"

    if src_hash == dst_hash:
        if (not keep_src
                and os.path.normcase(os.path.realpath(src_path))
                != os.path.normcase(os.path.realpath(dest_path))):
            try:
                os.remove(src_path)
            except OSError:
                pass
        if reserved_names is not None:
            reserved_names.add(os.path.normcase(safe_name))
        return dest_path, None, "reused"

    relation = classify_existing_file(
        dest_path, src_path,
        incoming_project_id=incoming_project_id,
        incoming_meta=incoming_meta,
        allow_replace_path=allow_replace_path,
        lookup_project_id=lookup_project_id,
        parse_jar=parse_jar,
        authors_equal_fn=authors_equal_fn,
    )

    if relation == "same_project":
        final_dest, err = install_file_atomic(
            src_path, dest_dir, safe_name,
            reserved_names=reserved_names, keep_src=keep_src)
        if not final_dest:
            return None, err, "failed"
        return final_dest, None, "replaced"

    if relation == "different_project":
        blocked = (set(reserved_names) if reserved_names is not None else set())
        blocked.add(os.path.normcase(safe_name))
        new_name, err = _pick_non_colliding_name(dest_dir, safe_name, blocked)
        if err:
            return None, err, "failed"
        final_dest, err = install_file_atomic(
            src_path, dest_dir, new_name,
            reserved_names=reserved_names, keep_src=keep_src)
        if not final_dest:
            return None, err, "failed"
        return final_dest, None, "renamed"

    return (
        None,
        "目标目录已存在无法确认归属的同名文件 %s，已保留原文件未覆盖" % safe_name,
        "preserved_conflict",
    )


def replace_installed_mod(src_path, dest_dir, old_path, filename=None, *,
                          project_id=None, incoming_meta=None, other_names=None,
                          lookup_project_id=None, parse_jar=None,
                          authors_equal_fn=None):
    target_name = filename if filename is not None else os.path.basename(src_path)
    safe_name, err = validate_download_filename(target_name)
    if err:
        return None, err, "install_failed"
    candidate_dest, err = resolve_safe_dest_path(dest_dir, safe_name)
    if err:
        return None, err, "install_failed"

    same_as_old = bool(
        old_path and os.path.normcase(os.path.realpath(old_path))
        == os.path.normcase(os.path.realpath(candidate_dest))
    )

    with tempfile.TemporaryDirectory(prefix="mcmm_rb_") as rb_dir:
        backup_path = None
        if (not same_as_old and os.path.isfile(candidate_dest)
                and not os.path.islink(candidate_dest)):
            backup_path = os.path.join(rb_dir, "backup.jar")
            try:
                shutil.copy2(candidate_dest, backup_path)
            except OSError:
                backup_path = None

        already_in_dest = is_same_dir(os.path.dirname(src_path), dest_dir)
        if already_in_dest:
            dest, install_err, action = src_path, None, (
                "replaced" if same_as_old else "installed"
            )
        else:
            dest, install_err, action = install_mod_file(
                src_path, dest_dir, safe_name,
                incoming_project_id=project_id,
                incoming_meta=incoming_meta,
                reserved_names=other_names,
                allow_replace_path=old_path,
                lookup_project_id=lookup_project_id,
                parse_jar=parse_jar,
                authors_equal_fn=authors_equal_fn,
            )

        if not dest:
            return None, install_err, "install_failed"

        if (not old_path or not os.path.exists(old_path)
                or os.path.normcase(os.path.realpath(old_path))
                == os.path.normcase(os.path.realpath(dest))):
            return dest, None, "ok"

        try:
            os.remove(old_path)
            return dest, None, "ok"
        except OSError as rm_err:
            old_base = os.path.basename(old_path)
            new_base = os.path.basename(dest)
            if action in ("installed", "renamed"):
                try:
                    os.remove(dest)
                except OSError as rb_err:
                    return None, (
                        "版本替换失败且回滚失败：无法删除旧文件 %s (%s)，"
                        "且撤销新文件 %s 失败 (%s)；磁盘上当前同时存在 %s 与 %s，请人工处理"
                        % (old_base, rm_err, new_base, rb_err, old_base, new_base)
                    ), "rollback_failed"
                return None, (
                    "版本替换失败：无法删除旧文件 %s (%s)，已安全回滚删除新安装文件 %s 并保留原模组"
                    % (old_base, rm_err, new_base)
                ), "rolled_back"

            if action == "replaced" and backup_path and os.path.isfile(backup_path):
                restored, rb_err = install_file_atomic(backup_path, dest_dir, new_base)
                if not restored:
                    return None, (
                        "版本替换失败且回滚失败：无法删除旧文件 %s (%s)，"
                        "且恢复原文件 %s 失败 (%s)；磁盘上当前同时存在 %s 与 %s，请人工处理"
                        % (old_base, rm_err, new_base, rb_err, old_base, new_base)
                    ), "rollback_failed"
                return None, (
                    "版本替换失败：无法删除旧文件 %s (%s)，已安全恢复原文件 %s 并保留原模组"
                    % (old_base, rm_err, new_base)
                ), "rolled_back"

            return None, (
                "版本替换失败：无法删除旧文件 %s (%s)；目标文件 %s 为预先存在的文件未执行删除回滚，"
                "磁盘上当前同时存在 %s 与 %s，请人工处理"
                % (old_base, rm_err, new_base, old_base, new_base)
            ), "rollback_failed"


def copy_file_atomic_cancellable(src_path, dst_path, cancel_token=None, chunk_size=1 << 16):
    """Copy a single file atomically with chunk-level cooperative cancellation.

    - Checks cancellation before starting and on every 64KB chunk.
    - Streams into a sibling `.mcmm_cp_*.tmp` file so cancellation never leaves a
      truncated or corrupted formal target file.
    - Commits via `os.replace()` inside `cancel_token.file_transaction()` when a token
      is supplied; always removes temporary staging file in `finally`.
    """
    from contextlib import nullcontext
    if cancel_token is not None:
        cancel_token.raise_if_cancelled()

    dst_dir = os.path.dirname(os.path.abspath(dst_path))
    os.makedirs(dst_dir, exist_ok=True)
    stage_path = None
    try:
        fd, stage_path = tempfile.mkstemp(prefix=".mcmm_cp_", suffix=".tmp", dir=dst_dir)
        with os.fdopen(fd, "wb") as dst_fp, open(src_path, "rb") as src_fp:
            while True:
                if cancel_token is not None:
                    cancel_token.raise_if_cancelled()
                chunk = src_fp.read(chunk_size)
                if not chunk:
                    break
                dst_fp.write(chunk)
            dst_fp.flush()
        try:
            shutil.copystat(src_path, stage_path)
        except OSError:
            pass
        tx_ctx = cancel_token.file_transaction() if cancel_token is not None else nullcontext()
        with tx_ctx:
            os.replace(stage_path, dst_path)
            stage_path = None
        return dst_path
    finally:
        if stage_path and os.path.lexists(stage_path):
            try:
                os.remove(stage_path)
            except OSError:
                pass
