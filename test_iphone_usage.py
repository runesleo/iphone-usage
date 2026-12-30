"""Offline tests: a fake ~/Library/Biome built in a temp dir, never the real one."""
from __future__ import annotations

import importlib
import json
import sqlite3
import struct
import sys
from pathlib import Path

import pytest

DAY = 86400.0
T0 = 815_000_000.0  # late 2026, in seconds since 2001


def event(t: float, starting: bool, bid: str) -> bytes:
    b = bid.encode()
    return (b"\x0a\x00\x00\x00" + b"\x10\x01\x18" + (b"\x01" if starting else b"\x00") + b"\x21" + struct.pack("<d", t)
            + b"\x32" + bytes([len(b)]) + b + b"J\x041.00h\x01\x00\x00")


@pytest.fixture
def mod(tmp_path, monkeypatch):
    dev = tmp_path / "streams/restricted/App.InFocus/remote/AAAA1111-0000-0000-0000-000000000000"
    dev.mkdir(parents=True)
    (dev / "tombstone").mkdir()
    blob = b"".join([
        event(T0, True, "com.example.chat"), event(T0 + 600, False, "com.example.chat"),              # 10 min
        event(T0 + DAY, True, "com.example.chat"), event(T0 + DAY + 300, False, "com.example.chat"),  # 5 min
        event(T0 + DAY, True, "com.apple.LocalAuthenticationUIService"),                              # system sheet
        event(T0 - 40 * DAY, True, "com.example.old"), event(T0 - 40 * DAY + 60, False, "com.example.old"),
        event(T0 + 2 * DAY, True, "com.example.game"),
        event(T0 + 2 * DAY + 6 * 3600, False, "com.example.game"),                                    # missed end
    ])
    (dev / "809921270077850").write_bytes(blob + blob)  # duplicated records count once
    (tmp_path / "sync").mkdir()
    con = sqlite3.connect(tmp_path / "sync/sync.db")
    con.execute("create table DevicePeer (device_identifier, me, name, model, platform, last_sync_date, protocol_version)")
    con.execute("insert into DevicePeer values ('AAAA1111-0000-0000-0000-000000000000', 0, null, '24B119', 2, 0, 5)")
    con.commit()
    con.close()
    monkeypatch.setenv("BIOME_ROOT", str(tmp_path))
    sys.path.insert(0, str(Path(__file__).parent))
    import iphone_usage
    return importlib.reload(iphone_usage)


def test_report_counts_opens_minutes_and_skips_system_ui(mod, tmp_path):
    out = tmp_path / "r.json"
    assert mod.main(["report", "aaaa", "--days", "30", "--json", str(out)]) == 0
    stats = json.loads(out.read_text())
    assert stats["com.example.chat"]["launches"] == 2
    assert stats["com.example.chat"]["minutes"] == 15.0
    assert stats["com.example.chat"]["active_days"] == 2
    assert stats["com.example.game"]["minutes"] == 0.0
    assert "com.example.old" not in stats  # outside the window
    assert not any(b.startswith("com.apple.LocalAuth") for b in stats)


def test_unused_lists_installed_apps_not_opened(mod, tmp_path):
    installed = tmp_path / "apps.json"
    installed.write_text(json.dumps({"com.example.chat": {}, "com.example.old": {}, "com.example.never": {}}))
    out = tmp_path / "u.json"
    assert mod.main(["unused", "AAAA", "--installed", str(installed), "--json", str(out)]) == 0
    rows = {r["bundle_id"]: r["last_used"] for r in json.loads(out.read_text())}
    assert set(rows) == {"com.example.old", "com.example.never"}
    assert rows["com.example.never"] is None and rows["com.example.old"]


def test_devices_and_bad_prefix(mod, capsys):
    assert mod.main(["devices"]) == 0
    assert "AAAA1111" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        mod.main(["report", "ZZZZ"])


def test_same_timestamp_switch_pairs_correctly(mod, tmp_path):
    dev = next((tmp_path / "streams/restricted/App.InFocus/remote").iterdir())
    (dev / "2").write_bytes(event(T0 + 3 * DAY, True, "com.example.a") + event(T0 + 3 * DAY + 120, True, "com.example.b")
                            + event(T0 + 3 * DAY + 120, False, "com.example.a") + event(T0 + 3 * DAY + 180, False, "com.example.b"))
    stats = mod.summarize(mod.device_events(dev))
    assert stats["com.example.a"]["minutes"] == 2.0 and stats["com.example.b"]["minutes"] == 1.0


def test_empty_device_dirs_do_not_make_prefix_ambiguous(mod, tmp_path):
    (tmp_path / "streams/restricted/App.InFocus/remote/AAAA2222-0000-0000-0000-000000000000").mkdir()
    assert mod.main(["report", "AAAA"]) == 0


def test_corrupt_sync_db_falls_back(mod, tmp_path, capsys):
    (tmp_path / "sync/sync.db").write_bytes(b"not a database")
    assert mod.main(["devices"]) == 0


def test_sync_db_symlink_loop(mod, tmp_path):
    db = tmp_path / "sync/sync.db"
    db.unlink()
    db.symlink_to(db.name)
    assert mod.peers() == {}


def test_permission_denied_points_to_full_disk_access(mod, monkeypatch):
    def deny(self):
        raise PermissionError("denied")
    monkeypatch.setattr(mod.Path, "iterdir", deny)
    with pytest.raises(SystemExit, match="Full Disk Access"):
        mod.main(["devices"])


def test_overlapping_sessions_and_duration_limit(mod):
    a, b, c = "com.example.a", "com.example.b", "com.example.c"
    stats = mod.summarize([
        (T0, True, a), (T0 + 59, True, b), (T0 + 60, False, a),
        (T0 + 90, True, c), (T0 + 179, False, b),
        (T0 + 90 + mod.MAX_SESSION_S, False, c),
    ])
    assert stats[a]["minutes"] == 1.0
    assert stats[b]["minutes"] == 0.0  # ended 89 seconds after displacement
    assert stats[c]["minutes"] == 0.0


def test_switch_overlap_and_late_orphan_end(mod):
    starts = [(T0, True, "A"), (T0 + 60, True, "B")]
    stats = mod.summarize(starts + [(T0 + 60.5, False, "A"), (T0 + 1860, False, "B")])
    assert stats["A"]["minutes"] == 1.0
    assert stats["B"]["minutes"] == 30.0

    stats = mod.summarize(starts + [(T0 + 3600, False, "B"), (T0 + 3660, False, "A")])
    assert stats["A"]["minutes"] == 0.0
    assert stats["B"]["minutes"] == 59.0


def test_false_header_overlapping_valid_event(mod):
    # The first timestamp byte doubles as the fake header's bundle field tag.
    t = struct.unpack("<d", b"\x32" + struct.pack("<d", T0)[1:])[0]
    valid = event(t, True, "com.example.app")[4:]
    h = b"\x10\x01\x18\x01\x21abc"
    assert mod.EVENT.match(h + valid)
    assert mod.parse_events(h + valid) == [(t, True, "com.example.app")]


def test_bundle_id_requires_complete_ascii_segments(mod):
    invalid = ["com.a\x00", "com.a\n", "com.\rb", "com.a\x1b[31m", "com.a b", "..",
               ".app", "app.", "com..app", "com.-app", "com.é", "app"]
    blob = b"".join(event(T0, True, bid) for bid in invalid)
    blob += event(T0, True, "com.bad").replace(b"bad", b"b\xffd")
    valid = "A1.2_test.X-y"
    blob += event(T0, True, valid)
    blob += event(T0, True, "com.truncated").split(b"ated")[0]
    assert mod.parse_events(blob) == [(T0, True, valid)]


def test_only_devices_with_user_events_participate_in_resolution(mod, capsys):
    root = mod.BIOME / mod.STREAM
    junk, system = root / "AAAA2222", root / "AAAA3333"
    junk.mkdir()
    system.mkdir()
    (junk / ".DS_Store").write_bytes(b"metadata")
    segment = system / "1"
    segment.write_bytes(event(T0, True, "com.apple.springboard"))
    assert mod.main(["devices"]) == 0
    output = capsys.readouterr().out
    assert "AAAA1111" in output and junk.name not in output and system.name not in output
    assert list(mod.device_dirs().values()) == [mod.resolve("aaaa")]
    assert mod.main(["report", "AAAA"]) == 0
    segment.write_bytes(event(T0, True, "com.example.app"))
    with pytest.raises(SystemExit, match="ambiguous"):
        mod.resolve("AAAA")


@pytest.mark.parametrize("prefix", ["", " \t "])
def test_empty_prefix(mod, prefix):
    with pytest.raises(SystemExit, match="empty"):
        mod.resolve(prefix)


def test_segment_rotation_and_permission_errors(mod, monkeypatch):
    dev = mod.resolve("AAAA")
    segment = dev / "rotated"
    segment.touch()
    original = Path.stat
    error = OSError

    def stat(path, *args, **kwargs):
        if path == segment:
            raise error("segment unavailable")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    assert mod.device_dirs() == {dev.name: dev}
    assert mod.resolve("aaaa") == dev
    error = PermissionError
    with pytest.raises(SystemExit, match="Full Disk Access"):
        mod.main(["report", "aaaa"])


@pytest.mark.parametrize("method", ["stat", "iterdir"])
def test_device_disappears_or_denies_access(mod, monkeypatch, method):
    dev = mod.resolve("AAAA")
    original = getattr(Path, method)
    error = FileNotFoundError

    def unavailable(path, *args, **kwargs):
        if path == dev:
            raise error("device unavailable")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, method, unavailable)
    assert mod.device_dirs() == {}
    error = PermissionError
    with pytest.raises(SystemExit, match="Full Disk Access"):
        mod.main(["devices"])


def test_stream_is_not_a_directory(mod, monkeypatch):
    monkeypatch.setattr(mod, "STREAM", "sync/sync.db")
    assert mod.device_dirs() == {}
    assert mod.main(["devices"]) == 1


@pytest.mark.parametrize("option,value", [("--days", "0"), ("--days", "-5"), ("--top", "0"), ("--top", "-1")])
def test_nonpositive_options(mod, capsys, option, value):
    with pytest.raises(SystemExit) as exc:
        mod.main(["report", "AAAA", option, value])
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert not output.out
    assert option in output.err and "positive integer" in output.err


@pytest.mark.parametrize("data", [123, None, True, "com.example.a"])
def test_installed_rejects_scalars(mod, tmp_path, data):
    path = tmp_path / "apps.json"
    path.write_text(json.dumps(data))
    with pytest.raises(SystemExit) as exc:
        mod.main(["unused", "AAAA", "--installed", str(path)])
    assert exc.value.code == f"--installed {path}: not a readable JSON list/object of bundle ids"


def test_sync_db_uri_special_characters(mod, tmp_path, monkeypatch, capsys):
    root = tmp_path / "Biome#?%20"
    root.mkdir()
    for name in ("streams", "sync"):
        (tmp_path / name).rename(root / name)
    monkeypatch.setenv("BIOME_ROOT", str(root))
    importlib.reload(mod)
    assert mod.main(["devices"]) == 0
    assert "24B119" in capsys.readouterr().out


def test_json_missing_parent(mod, tmp_path):
    path = tmp_path / "missing" / "report.json"
    with pytest.raises(SystemExit) as exc:
        mod.main(["report", "AAAA", "--json", str(path)])
    assert str(exc.value.code).startswith(f"--json {path}: cannot write output (")
    assert not path.exists()


def test_json_preserves_symlink(mod, tmp_path):
    target = tmp_path / "output" / "report.json"
    target.parent.mkdir()
    target.write_text("{}")
    link = tmp_path / "out.json"
    link.symlink_to(target.relative_to(tmp_path))
    assert mod.main(["report", "AAAA", "--json", str(link)]) == 0
    assert link.is_symlink()
    assert json.loads(target.read_text())["com.example.chat"]["minutes"] == 15.0


@pytest.mark.parametrize("fail", [False, True])
def test_atomic_json_replacement(mod, tmp_path, monkeypatch, fail):
    directory = tmp_path / "output"
    directory.mkdir()
    path = directory / "report.json"
    path.write_bytes(b"original")
    data = {"app": "café"}
    expected = (json.dumps(data, ensure_ascii=False, indent=1) + "\n").encode()
    replace = mod.os.replace
    calls = []

    def check_replace(src, dst):
        assert Path(src).parent == directory
        assert Path(src).read_bytes() == expected
        assert Path(dst) == path and path.read_bytes() == b"original"
        calls.append(src)
        if fail:
            raise PermissionError("denied")
        replace(src, dst)

    monkeypatch.setattr(mod.os, "replace", check_replace)
    if fail:
        with pytest.raises(SystemExit, match="cannot write output"):
            mod.emit(data, str(path))
        assert path.read_bytes() == b"original"
    else:
        mod.emit(data, str(path))
        assert path.read_bytes() == expected
    assert len(calls) == 1
    assert list(directory.iterdir()) == [path]
