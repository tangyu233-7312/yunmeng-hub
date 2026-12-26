"""云梦枢离线 SQLite 备份。关闭程序后运行，恢复始终写入新目录。"""

from __future__ import annotations

import argparse
import getpass
import os
import shutil
import sqlite3
import stat
import tempfile
import zipfile
from contextlib import closing
from datetime import datetime
from pathlib import Path, PureWindowsPath

from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from dotenv import dotenv_values, set_key

MAGIC = b"YMHUB\x01"
DB = "data/app.sqlite3"
CONFIGS = (".env", "config/.env", "config/.secrets.env")
TREES = ("data/chroma", "data/media")
CHUNK = 1024 * 1024


def _cipher(password, salt, nonce):
    if not password:
        raise ValueError("备份密码不能为空")
    key = Scrypt(salt=salt, length=32, n=2**15, r=8, p=1).derive(
        password.encode("utf-8")
    )
    return Cipher(algorithms.AES(key), modes.GCM(nonce))


def _checked(path: Path) -> Path:
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise ValueError("备份范围内有链接或目录联接，请先核实数据位置")
    return path


def _files(root):
    for name in ("data", "config", DB, *CONFIGS):
        _checked(root / name)
    for name in CONFIGS:
        if (root / name).is_file():
            yield root / name
    for tree in TREES:
        folder = _checked(root / tree)
        if not folder.exists():
            continue
        if not folder.is_dir():
            raise ValueError("记忆或媒体目录无效")
        pending = [folder]
        while pending:
            for path in pending.pop().iterdir():
                if _checked(path).is_dir():
                    pending.append(path)
                elif path.is_file():
                    yield path
                else:
                    raise ValueError("目录包含无法备份的特殊文件")


def _settings(root):
    return {
        name: dotenv_values(root / name, encoding="utf-8-sig", interpolate=False)
        for name in CONFIGS
        if (root / name).is_file()
    }


def _validate_layout(root, settings):
    for config in settings.values():
        backend = config.get("HNE_DB_BACKEND")
        mysql = config.get("HNE_MYSQL_HOST") or config.get("HNE_MYSQL_USER")
        if (backend or ("mysql" if mysql else "sqlite")).lower() != "sqlite":
            raise ValueError("只支持 SQLite，请单独备份 MySQL")
        for key, default in (
            ("HNE_DATA_DIR", "."),
            ("HNE_SQLITE_PATH", DB),
            ("HNE_CHROMA_PERSIST_DIR", TREES[0]),
        ):
            value = config.get(key) or default
            if (root / value).resolve() != (root / default).resolve():
                raise ValueError(f"检测到自定义 {key}，工具仅支持默认目录布局，已停止")


def _verify_database(path, settings):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        if conn.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("SQLite 完整性检查未通过")
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if not {"narrative_sessions", "messages", "users", "llm_providers"} <= tables:
            raise ValueError("没有找到完整的云梦枢数据库")
        # 只读验证存档内的模型配置能否由随附密钥解开，不输出明文。
        keys = set()
        for config in settings.values():
            key = config.get("HNE_API_KEY_ENCRYPTION_KEY")
            if key:
                try:
                    Fernet(key.encode("ascii"))
                    keys.add(key)
                except ValueError:
                    continue
        for (entry,) in conn.execute(
            "SELECT api_key_encrypted FROM llm_providers WHERE api_key_encrypted <> ''"
        ):
            if len(keys) != 1:
                raise ValueError(
                    "存档的模型密钥缺失或冲突，请检查 .env 和 config/.secrets.env"
                )
            try:
                Fernet(next(iter(keys)).encode("ascii")).decrypt(entry)
            except InvalidToken as exc:
                raise ValueError("配置密钥与模型数据不匹配，未建立可用备份") from exc


def _inventory(root):
    return {
        path: (path.stat().st_size, path.stat().st_mtime_ns) for path in _files(root)
    }


class _EncryptedWriter:
    """ZipFile 使用不可寻址的输出流，压缩数据直接加密，不落明文压缩包。"""

    def __init__(self, out, password):
        self.out = out
        salt, nonce = os.urandom(16), os.urandom(12)
        self.ctx = _cipher(password, salt, nonce).encryptor()
        header = MAGIC + salt + nonce
        self.ctx.authenticate_additional_data(header)
        out.write(header)

    def write(self, data):
        self.out.write(self.ctx.update(data))
        return len(data)

    def flush(self):
        self.out.flush()

    def finish(self):
        self.out.write(self.ctx.finalize())
        self.out.write(self.ctx.tag)


def backup(root: Path, destination: Path, password: str):
    root = root.resolve(strict=True)
    destination = destination.absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("目标已存在，请换个文件名")
    if len(password) < 10:
        raise ValueError("请使用至少 10 个字符的独立密码")
    if any(destination.resolve().is_relative_to(root / d) for d in ("data", "config")):
        raise ValueError("请将备份放在 data 和 config 目录之外")
    files = _inventory(root)
    settings = _settings(root)
    _validate_layout(root, settings)
    database = root / DB
    if not database.is_file():
        raise ValueError("此目录下没有 data/app.sqlite3")
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        snapshot = Path(tmp) / "snapshot.sqlite3"
        archive = Path(tmp) / "archive"
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
            version = conn.execute("PRAGMA data_version").fetchone()
            with closing(sqlite3.connect(snapshot)) as out:
                conn.backup(out)
            _verify_database(snapshot, settings)
            with archive.open("xb") as out:
                encrypted = _EncryptedWriter(out, password)
                with zipfile.ZipFile(
                    encrypted, "w", zipfile.ZIP_DEFLATED, compresslevel=3
                ) as z:
                    z.write(snapshot, DB)
                    for path in files:
                        z.write(path, path.relative_to(root).as_posix())
                encrypted.finish()
                out.flush()
                os.fsync(out.fileno())
            if version != conn.execute(
                "PRAGMA data_version"
            ).fetchone() or files != _inventory(root):
                raise ValueError("检测到数据正在变化，请退出云梦枢再备份")
        # 同卷发布已完成的文件，禁止替换已有备份。
        if os.name == "nt":
            archive.rename(destination)
        else:
            os.link(archive, destination)


def _decrypt(source, password, output):
    header = source.read(len(MAGIC) + 28)
    if len(header) != len(MAGIC) + 28 or not header.startswith(MAGIC):
        raise ValueError("备份格式无效或版本不支持")
    ctx = _cipher(password, header[-28:-12], header[-12:]).decryptor()
    ctx.authenticate_additional_data(header)
    tail = b""
    while part := source.read(CHUNK):
        buf = tail + part
        output.write(ctx.update(buf[:-16]))
        tail = buf[-16:]
    try:
        output.write(ctx.finalize_with_tag(tail))
    except (InvalidTag, ValueError) as exc:
        raise ValueError("密码不正确或备份已损坏") from exc
    output.seek(0)


def _reserved(part):
    if hasattr(os.path, "isreserved"):
        return os.path.isreserved(part)
    return PureWindowsPath(part).is_reserved()


def _extract(z, folder):
    for info in z.infolist():
        name = info.filename
        if name not in (DB, *CONFIGS) and not name.startswith(
            tuple(t + "/" for t in TREES)
        ):
            raise ValueError("备份含有未知文件")
        if (
            "\\" in name
            or ":" in name
            or stat.S_ISLNK(info.external_attr >> 16)
            or any(
                part in ("", ".", "..") or part.endswith((" ", ".")) or _reserved(part)
                for part in name.split("/")
            )
        ):
            raise ValueError("备份包含不允许的路径")
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with z.open(info) as src, target.open("xb") as dst:
            shutil.copyfileobj(src, dst, CHUNK)


def restore(source: Path, destination: Path, password: str):
    destination = destination.absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("为保护现有数据，只能恢复到尚不存在的新目录")
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        folder = Path(tmp) / "restored"
        folder.mkdir(mode=0o700)
        with tempfile.SpooledTemporaryFile(max_size=8 * CHUNK, dir=tmp) as archive:
            with source.open("rb") as src:
                _decrypt(src, password, archive)
            with zipfile.ZipFile(archive) as z:
                _extract(z, folder)
        settings = _settings(folder)
        # 恢复副本必须跟随新根目录，不能再指向原存档。
        for name, config in settings.items():
            for key, value in (
                ("HNE_SQLITE_PATH", DB),
                ("HNE_CHROMA_PERSIST_DIR", TREES[0]),
                ("HNE_DATA_DIR", ""),
                ("HNE_LOG_DIR", "data/logs"),
            ):
                if config.get(key):
                    set_key(str(folder / name), key, value, quote_mode="never")
        _verify_database(folder / DB, _settings(folder))
        if destination.exists() or destination.is_symlink():
            raise FileExistsError("恢复目录已存在，已停止")
        folder.rename(destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["backup", "restore"], nargs="?")
    parser.add_argument("source", type=Path, nargs="?", help="数据根目录或待恢复的备份文件")
    parser.add_argument("destination", type=Path, nargs="?", help="新备份文件或尚不存在的目录")
    args = parser.parse_args()
    print(
        "请先完全退出云梦枢，包括托盘和后端。仅适用于默认 SQLite 布局，环境变量覆盖的外部目录不在备份范围内。"
    )
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    if not args.action:
        mode = input(
            "1 备份源码版，2 备份桌面版，3 备份指定目录，4 恢复到新目录，其他键退出 > "
        ).strip()
        if mode not in ("1", "2", "3", "4"):
            return
        args.action = "restore" if mode == "4" else "backup"
        if mode == "1":
            args.source = Path(__file__).resolve().parents[1]
        elif mode == "2":
            args.source = Path(os.environ["APPDATA"]) / "云梦枢"
        else:
            args.source = Path(input("请拖入备份包或数据根目录 > ").strip().strip('"'))
    if args.source is None:
        parser.error("需要提供来源路径")
    creating = args.action == "backup"
    if creating:
        # 真实环境变量的优先级高于配置文件，避免把另一个目录里的旧档当成当前档。
        _validate_layout(args.source.resolve(), {"环境变量": os.environ})
    dest = args.destination or args.source.resolve().parent / (
        f"云梦枢-{stamp}.ymbackup" if creating else f"云梦枢恢复-{stamp}"
    )
    print(f"来源 {args.source}\n目标 {dest}")
    password = getpass.getpass("备份密码（输入不回显，遗忘后无法恢复）> ")
    if creating and getpass.getpass("请再次输入密码 > ") != password:
        raise ValueError("两次密码不一致")
    (backup if creating else restore)(args.source, dest, password)
    print("操作成功，原存档未替换。请妥善保存备份密码或恢复出的明文副本。")


if __name__ == "__main__":
    try:
        main()
    except (
        OSError,
        ValueError,
        sqlite3.Error,
        zipfile.BadZipFile,
        EOFError,
        KeyboardInterrupt,
    ) as exc:
        print(f"未完成操作。{exc}")
        raise SystemExit(1) from None
