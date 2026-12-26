"""离线备份和恢复只读写临时的合成档案。"""

import secrets
import sqlite3
import zipfile
from contextlib import closing

import pytest
from cryptography.fernet import Fernet
from scripts.story_backup import DB, _extract, backup, restore

pytestmark = pytest.mark.integration
PASSWORD = secrets.token_urlsafe(24)


@pytest.fixture
def story(tmp_path):
    root = tmp_path / "云梦枢"
    key = Fernet.generate_key()
    files = {
        "data/chroma/vectors.dat": b"my vectors",
        "data/media/imagegen/配图.png": b"my illustrations",
        "data/logs/debug.log": b"private logging",
        "config/.secrets.env": b"HNE_API_KEY_ENCRYPTION_KEY=" + key + b"\n",
        "config/.env": f"HNE_DB_BACKEND=sqlite\nHNE_SQLITE_PATH={root.as_posix()}/{DB}\n".encode(),
    }
    for name, value in files.items():
        (root / name).parent.mkdir(exist_ok=True, parents=True)
        (root / name).write_bytes(value)
    with closing(sqlite3.connect(root / DB)) as c, c:
        c.executescript("""
        CREATE TABLE narrative_sessions (id INTEGER);
        CREATE TABLE messages (content TEXT);
        CREATE TABLE users (id INTEGER);
        CREATE TABLE llm_providers (api_key_encrypted TEXT);
        INSERT INTO messages (content) VALUES ('第一章');
        """)
        c.execute(
            "INSERT INTO llm_providers VALUES (?)",
            (Fernet(key).encrypt(b"dummy").decode(),),
        )
    return root, tmp_path / "a.ymbackup", tmp_path / "新目录"


def test_roundtrip_and_no_replace(story):
    root, pack, copy = story
    backup(root, pack, PASSWORD)
    assert b"secrets.env" not in pack.read_bytes()
    with pytest.raises(FileExistsError):
        backup(root, pack, PASSWORD)
    with pytest.raises(FileExistsError):
        restore(pack, root, PASSWORD)
    restore(pack, copy, PASSWORD)
    with closing(sqlite3.connect(copy / DB)) as c:
        assert c.execute("SELECT content FROM messages").fetchone() == ("第一章",)
    assert "HNE_SQLITE_PATH=data/app.sqlite3" in (copy / "config/.env").read_text()
    for name in [
        "data/chroma/vectors.dat",
        "data/media/imagegen/配图.png",
        "config/.secrets.env",
    ]:
        assert (copy / name).read_bytes() == (root / name).read_bytes()
    assert not (copy / "data/logs").exists()


@pytest.mark.parametrize("corrupt", [True, False])
def test_backup_verifies_before_publishing(story, corrupt):
    root, pack, copy = story
    backup(root, pack, PASSWORD)
    if corrupt:
        pack.write_bytes(pack.read_bytes()[:-7])
    with pytest.raises(ValueError, match="密码不正确或备份已损坏"):
        restore(pack, copy, PASSWORD if corrupt else "不正确的密码")
    assert not copy.exists()


@pytest.mark.parametrize(
    "setting",
    [
        "HNE_DB_BACKEND=mysql",
        "HNE_SQLITE_PATH=external.db",
        "HNE_CHROMA_PERSIST_DIR=D:/other",
        "HNE_API_KEY_ENCRYPTION_KEY=bad",
    ],
)
def test_refuse_incomplete_backup(story, setting):
    root, pack, _ = story
    file = "config/.secrets.env" if "ENCRYPTION" in setting else "config/.env"
    (root / file).write_text(setting)
    with pytest.raises(ValueError):
        backup(root, pack, PASSWORD)
    assert not pack.exists()


@pytest.mark.parametrize(
    "name", ["data/chroma/../../other", "data/media/a:stream", "data/other"]
)
def test_reject_unexpected_restore_paths(tmp_path, name):
    with zipfile.ZipFile(tmp_path / "fixture.zip", "w") as z:
        z.writestr(name, "x")
    with zipfile.ZipFile(tmp_path / "fixture.zip") as z, pytest.raises(ValueError):
        _extract(z, tmp_path / "out")
    assert not (tmp_path / "out").exists()
