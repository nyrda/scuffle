"""Real updater/store integration with tiny, independently written TACT data.

The synthetic Wow.exe is inert test text. No installed game, prefix, account,
public network endpoint, or actual game executable is used by these tests.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import errno
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import threading

import pytest

from scuffle.ngdp.cdn import CDNClient
from scuffle.library import Library, LibraryError as UpdateError, Updater as LibraryUpdater


@contextmanager
def install_lock(root, create=False):
    library = Library(root)
    if create:
        library.create()
    with library.locked():
        yield library


def installed_state(root, product="wowf"):
    return Library(root).state(product)


def game_running(root, product="wowf"):
    return Library(root).running(product)


def Updater(root, client, product="wowf", **kwargs):
    return LibraryUpdater(Library(root), product, client, **kwargs)
from scuffle.ngdp.formats import FormatError, parse_psv
from scuffle.ngdp.store import CascSource, CascStore, SPAN_HEADER_SIZE, StoreError, bucket_for_key
from test_cdn import index_file


def md5(value):
    return hashlib.md5(value).digest()


def client_record(product="wowf", folder="_forever_", version="0.0.1.1"):
    """What Scuffle records of an installed client, for tests that need no files of it."""
    return {"product": product, "version": version, "region": "eu", "locale": "enUS", "folder": folder,
            "build_config": "ab" * 16, "cdn_config": "cd" * 16,
            "version_record": {"BuildConfig": "ab" * 16, "CDNConfig": "cd" * 16, "VersionsName": version},
            "cdn_record": {"Path": "tpr/wow", "Hosts": "fixture.invalid"}}


@dataclass(frozen=True)
class Object:
    decoded: bytes
    encoded: bytes
    ckey: bytes
    ekey: bytes


def object_for(payload):
    frame = b"N" + payload
    header = (b"BLTE" + struct.pack(">I", 36) + b"\x0f\0\0\x01"
              + struct.pack(">II", len(frame), len(payload)) + md5(frame))
    return Object(payload, header + frame, md5(payload), md5(header))


def tags(count, masks=None, *, region="eu", locale="enUS"):
    masks = masks or {}
    width = (count + 7) // 8
    all_entries = ((1 << count) - 1) << (width * 8 - count)
    names = [("Windows", 1), ("x86_64", 2), (region.upper(), 3), (locale, 4),
             ("speech", 5), ("text", 5)]
    return b"".join(name.encode() + b"\0" + kind.to_bytes(2, "big")
                    + masks.get(name, all_entries).to_bytes(width, "big")
                    for name, kind in names)


def install_manifest(files, *, region="eu", locale="enUS"):
    rows = b"".join(name.encode() + b"\0" + obj.ckey
                    + len(obj.decoded).to_bytes(4, "big") for name, obj in files)
    return (b"IN\x01\x10" + (6).to_bytes(2, "big")
            + len(files).to_bytes(4, "big") + tags(len(files), region=region, locale=locale) + rows)


def download_manifest(objects, *, region="eu", locale="enUS"):
    # DL v1, signed priorities, and all supported selection dimensions.
    rows = b"".join(obj.ekey + len(obj.encoded).to_bytes(5, "big")
                    + priority.to_bytes(1, "big", signed=True)
                    for obj, priority in objects)
    return (b"DL\x01\x10\0" + len(objects).to_bytes(4, "big")
            + (6).to_bytes(2, "big") + rows + tags(len(objects), region=region, locale=locale))


def encoding_manifest(objects):
    # EN has independent sorted CKey and EKey pages, real page MD5s, and one
    # encoding specification. It does not need to contain a mapping to itself.
    unique = {obj.ckey: obj for obj in objects}
    c_rows = b"".join(b"\x01" + len(obj.decoded).to_bytes(5, "big")
                      + obj.ckey + obj.ekey for obj in sorted(unique.values(), key=lambda o: o.ckey))
    e_rows = b"".join(obj.ekey + bytes(4) + len(obj.encoded).to_bytes(5, "big")
                      for obj in sorted(unique.values(), key=lambda o: o.ekey))
    assert len(c_rows) < 1024 and len(e_rows) < 1024
    cp, ep = c_rows.ljust(1024, b"\0"), e_rows.ljust(1024, b"\0")
    specs = b"n\0"
    head = b"EN\x01\x10\x10" + struct.pack(">HHIIBI", 1, 1, 1, 1, 0, len(specs))
    return head + specs + cp[6:22] + md5(cp) + cp + ep[:16] + md5(ep) + ep


class SyntheticBuild:
    def __init__(self, version="0.0.1.1", *, executable_path="Wow.exe", changed=b"version one",
                 region="eu", locale="enUS", shared_keyring=None, version_keyring=None,
                 product="wowf", folder="_forever_", archive_group=None):
        self.common = object_for(b"unchanged content kept across builds")
        self.changed = object_for(changed)
        self.wow = object_for(b"MZ\0inert synthetic executable; never run\n" + changed)
        self.files = [(executable_path, self.wow), ("Interface/client.txt", self.changed)]
        # One legacy WoW root block, with a file ID, CKey, and unnamed hash.
        root_bytes = (struct.pack("<III", 1, 0, 0xffffffff) + struct.pack("<I", 1)
                      + self.common.ckey + bytes(8))
        self.root = object_for(root_bytes)
        self.install = object_for(install_manifest(self.files, region=region, locale=locale))
        self.download = object_for(download_manifest([(self.common, 0), (self.changed, 1), (self.wow, 2)],
                                                     region=region, locale=locale))
        self.encoding = object_for(encoding_manifest([self.common, self.changed, self.wow, self.root,
                                                     self.install, self.download]))
        self.objects = {obj.ekey: obj.encoded for obj in [self.common, self.changed, self.wow,
                         self.root, self.install, self.download, self.encoding]}
        lines = [f"build-uid = wowf", f"build-name = WOW-{version}", f"root = {self.root.ckey.hex()}"]
        for name in ["encoding", "install", "download"]:
            obj = getattr(self, name)
            lines += [f"{name} = {obj.ckey.hex()} {obj.ekey.hex()}",
                      f"{name}-size = {len(obj.decoded)} {len(obj.encoded)}"]
        build = ("\n".join(lines) + "\n").encode()
        self.indexes = dict([archive_group] if archive_group else [])
        cdn = (f"archives = {'ab' * 16}\narchive-group = {archive_group[0]}\n".encode() if archive_group
               else b"archives =\n")
        product = json.dumps({"all": {"config": {"product": product, "update_method": "ngdp",
                                                   "supported_locales": [locale],
                                                   "shared_container_default_subfolder": folder}}}).encode()
        self.configs = {md5(data).hex(): data for data in [build, cdn, product]}
        for keyring in [version_keyring, shared_keyring]:
            if keyring is not None:
                self.configs[md5(keyring).hex()] = keyring
        self.shared_keyring = md5(shared_keyring).hex() if shared_keyring is not None else None
        self.version = {"Region": region, "VersionsName": version, "BuildConfig": md5(build).hex(),
                        "CDNConfig": md5(cdn).hex(), "ProductConfig": md5(product).hex(),
                        "KeyRing": md5(version_keyring).hex() if version_keyring is not None else ""}
        self.cdn = {"Name": region, "Path": "tpr/wow", "Hosts": "fixture.invalid",
                    "Servers": "https://fixture.invalid", "ConfigPath": "tpr/configs/data"}


class FixtureCDN:
    """Only transport is replaced; formats, hashes, plans, and CASC are real."""
    def __init__(self, build, cache, *, interrupt_after=None, payloads=None):
        self.build, self.cache = build, Path(cache)
        self.cache.mkdir(parents=True, exist_ok=True)
        self.interrupt_after = interrupt_after
        self.payloads = payloads or {}
        self.fetched_keys, self.metadata_keys = [], []
        self.config_keys = []
        self.archive_config = None

    def discover(self):
        return self.build.version.copy(), self.build.cdn.copy()

    def runtime_keyring(self):
        return self.build.version.get("KeyRing") or self.build.shared_keyring or None

    def get_config(self, key):
        self.config_keys.append(key)
        result = self.cache / key
        result.write_bytes(self.build.configs[key])
        assert md5(result.read_bytes()).hex() == key
        return result

    get_product_config = get_config

    def configure_archives(self, config):
        self.archive_config = config

    def get_object(self, key, size=None):
        self.metadata_keys.append(key)
        result = self.cache / key.hex()
        result.write_bytes(self.payloads.get(key, self.build.objects[key]))
        return result

    def prepare_indexes(self, progress=None):
        if progress:
            progress(0, 0)

    def fetch_many(self, entries, *, as_bytes=False, **kwargs):
        for entry in entries:
            if self.interrupt_after is not None and len(self.fetched_keys) == self.interrupt_after:
                raise KeyboardInterrupt
            self.fetched_keys.append(entry.ekey)
            payload = self.payloads.get(entry.ekey, self.build.objects[entry.ekey])
            if as_bytes:
                yield entry, payload
            else:
                result = self.cache / entry.ekey.hex()
                result.write_bytes(payload)
                yield entry, result

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


@contextmanager
def updater_for(root, client, **kwargs):
    with install_lock(root, create=True):
        updater = Updater(root, client, **kwargs)
        try:
            yield updater
        finally:
            updater.close()


def run_build(root, client, **kwargs):
    with updater_for(root, client, **kwargs) as updater:
        return updater.run()


def corrupt_stored_object(root, ekey):
    """Flip a body byte without damaging the durable span or BLTE table."""
    with CascStore(root) as store:
        location = dict(store.iter_entries())[ekey]
        segment = store.data_dir / location.archive
    with segment.open("r+b") as stream:
        stream.seek(location.offset + SPAN_HEADER_SIZE + location.size - 1)
        last = stream.read(1)
        assert last
        stream.seek(-1, 1)
        stream.write(bytes([last[0] ^ 1]))
    return location, segment.read_bytes()


def damage_activation_artifact(root, build, artifact, damage):
    if artifact == "build_info":
        path = root / ".build.info"
    elif artifact == "flavor_info":
        path = root / "_forever_/.flavor.info"
    elif artifact == "published_index":
        bucket = f"{bucket_for_key(build.wow.ekey):02x}"
        path, = (root / "Data/data").glob(bucket + "*.idx")
    else:
        key = build.version["BuildConfig" if artifact == "build_config" else "CDNConfig"]
        path = root / "Data/config" / key[:2] / key[2:4] / key
    canonical = path.read_bytes()
    if damage == "missing":
        path.unlink()
    else:
        corrupted = bytearray(canonical)
        corrupted[4 if artifact == "published_index" else -1] ^= 1
        path.write_bytes(corrupted)
    return path, canonical


@contextmanager
def public_fixture_server(build, *, outage=lambda path: None):
    """Serve public NGDP routes locally and retain request headers for review.

    outage says for a path how its connection breaks now: "refused" before an answer, or "cut" midway.
    """
    requests = []
    routes = {}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def do_GET(self):
            requests.append((self.path, dict(self.headers)))
            payload = routes.get(self.path)
            broken = outage(self.path)
            if broken:
                self.close_connection = True
            if broken == "refused":
                return
            self.send_response(200 if payload is not None else 404)
            self.send_header("Content-Length", str(len(payload) if payload is not None else 0))
            self.end_headers()
            if payload is not None:
                self.wfile.write(payload[:len(payload) // 2] if broken == "cut" else payload)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    origin = f"http://127.0.0.1:{httpd.server_port}"
    cdn = build.cdn | {"Servers": origin}
    for path, record in [("/versions", build.version), ("/cdns", cdn)]:
        routes[path] = ("|".join(record) + "\n" + "|".join(record.values()) + "\n").encode()
    routes["/wow/versions"] = ("Region!STRING:0|KeyRing!HEX:16\n"
                               + build.version["Region"] + "|" + (build.shared_keyring or "") + "\n").encode()
    for key, payload in build.configs.items():
        for kind in ["tpr/wow/config", "tpr/configs/data"]:
            routes[f"/{kind}/{key[:2]}/{key[2:4]}/{key}"] = payload
    for key, payload in build.objects.items():
        value = key.hex()
        routes[f"/tpr/wow/data/{value[:2]}/{value[2:4]}/{value}"] = payload
    for key, payload in build.indexes.items():
        routes[f"/tpr/wow/data/{key[:2]}/{key[2:4]}/{key}.index"] = payload
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield origin, requests
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


def test_empty_full_install_uses_real_anonymous_cdn_and_casc(tmp_path):
    build = SyntheticBuild()
    root = tmp_path / "new install"
    events = []
    with public_fixture_server(build) as (origin, requests):
        with CDNClient(tmp_path / "cache", "eu", "wowf", metadata_base=origin, allow_http=True,
                       workers=2, retries=1, timeout=2) as client:
            result = run_build(root, client, progress=events.append)
    assert result["complete"] is True
    assert result["downloaded_objects"] == len(build.objects) - 3
    assert installed_state(root)["build_config"] == build.version["BuildConfig"]
    assert (root / "_forever_/Wow.exe").read_bytes() == build.wow.decoded
    assert (root / "_forever_/INTERFACE/client.txt").read_bytes() == build.changed.decoded
    assert (root / "_forever_/Wow.exe").stat().st_mode & 0o111
    assert not (root / ".scuffle/clients/wowf/pending.json").exists()
    assert events[-1]["stage"] == "complete"
    row, = parse_psv((root / ".build.info").read_bytes())
    assert row["Build Key"] == build.version["BuildConfig"] and row["Product"] == "wowf"
    assert "Windows x86_64 EU? enUS speech?" in row["Tags"]
    with CascSource(root) as source:
        for key, payload in build.objects.items():
            assert source.read(key) == payload
    assert requests
    for path, headers in requests:
        assert path.startswith(("/versions", "/cdns", "/wow/versions", "/tpr/"))
        assert not {"authorization", "cookie", "proxy-authorization"} & {key.lower() for key in headers}


def test_same_build_reuses_all_objects_and_update_preserves_common_location(tmp_path):
    root, build = tmp_path / "install", SyntheticBuild()
    run_build(root, FixtureCDN(build, tmp_path / "first"))
    user_config = root / "_forever_/WTF/Config.wtf"
    user_config.parent.mkdir(exist_ok=True)
    user_config.write_bytes(b'SET readTOS "1"\nSET gxResolution "2560x1440"\n')
    user_bytes = user_config.read_bytes()
    with CascStore(root) as store:
        old_locations = dict(store.iter_entries())
        old_count = store.count
    repeated = FixtureCDN(build, tmp_path / "repeat")
    result = run_build(root, repeated)
    assert result["downloaded_objects"] == 0
    assert not repeated.metadata_keys and not repeated.fetched_keys
    changed = SyntheticBuild("0.0.1.2", changed=b"version two")
    update_client = FixtureCDN(changed, tmp_path / "update")
    result = run_build(root, update_client)
    assert result["version"] == "0.0.1.2" and result["complete"]
    assert user_config.read_bytes() == user_bytes
    assert changed.common.ekey not in update_client.fetched_keys + update_client.metadata_keys
    assert (root / "_forever_/Wow.exe").read_bytes() == changed.wow.decoded
    assert (root / "_forever_/INTERFACE/client.txt").read_bytes() == changed.changed.decoded
    with CascStore(root) as store:
        locations = dict(store.iter_entries())
        assert all(locations[key] == location for key, location in old_locations.items())
        assert store.count == old_count + len(changed.objects.keys() - build.objects.keys())
        assert store.verify(changed.common.ekey)
    with updater_for(root, FixtureCDN(changed, tmp_path / "verify")) as updater:
        assert updater.verify()["ok"] is True


def test_partial_transfer_resumes_without_refetching_stored_objects(tmp_path):
    root, build = tmp_path / "install", SyntheticBuild()
    interrupted = FixtureCDN(build, tmp_path / "first", interrupt_after=1)
    with pytest.raises(KeyboardInterrupt):
        run_build(root, interrupted)
    assert len(interrupted.fetched_keys) == 1
    assert installed_state(root) is None
    assert not (root / ".build.info").exists()
    assert not (root / "_forever_/Wow.exe").exists()
    assert json.loads((root / ".scuffle/clients/wowf/pending.json").read_text())["phase"] == "downloading"
    with CascStore(root) as store:
        retained = dict(store.iter_entries())
        assert len(retained) == 4
    resumed = FixtureCDN(build, tmp_path / "second")
    result = run_build(root, resumed)
    assert result["downloaded_objects"] == len(build.objects) - len(retained)
    assert not set(retained) & set(resumed.fetched_keys + resumed.metadata_keys)
    assert result["complete"]
    with CascStore(root) as store:
        assert all(dict(store.iter_entries())[key] == location for key, location in retained.items())


def test_verify_checks_the_installed_build_while_an_update_waits(tmp_path):
    root, build = tmp_path / "install", SyntheticBuild()
    run_build(root, FixtureCDN(build, tmp_path / "first"))
    changed = SyntheticBuild("0.0.1.2", changed=b"version two")
    with pytest.raises(KeyboardInterrupt):
        run_build(root, FixtureCDN(changed, tmp_path / "update", interrupt_after=0))
    assert json.loads((root / ".scuffle/clients/wowf/pending.json").read_text())["phase"] == "downloading"
    # The plan describes the new build now. The installed one is still whole.
    with updater_for(root, FixtureCDN(changed, tmp_path / "verify")) as updater:
        report = updater.verify()
    assert report["ok"], report["errors"]
    (root / "_forever_/INTERFACE/client.txt").write_bytes(b"damaged")
    with updater_for(root, FixtureCDN(changed, tmp_path / "again")) as updater:
        report = updater.verify()
    assert [error["path"] for error in report["errors"]] == ["INTERFACE/client.txt"]
    run_build(root, FixtureCDN(changed, tmp_path / "finish"))
    assert not (root / ".scuffle/clients/wowf/installed-plan.sqlite").exists()
    with updater_for(root, FixtureCDN(changed, tmp_path / "after")) as updater:
        assert updater.verify()["ok"]


@pytest.mark.parametrize("mode", ["truncated", "corrupted"])
def test_bad_update_object_cannot_activate_over_previous_install(tmp_path, mode):
    root, old = tmp_path / "install", SyntheticBuild()
    run_build(root, FixtureCDN(old, tmp_path / "old"))
    before_state = (root / ".scuffle/clients/wowf/state.json").read_bytes()
    before_info = (root / ".build.info").read_bytes()
    build = SyntheticBuild("0.0.1.2", changed=b"new bytes")
    payload = build.wow.encoded
    bad = payload[:-1] if mode == "truncated" else payload[:-1] + bytes([payload[-1] ^ 1])
    client = FixtureCDN(build, tmp_path / "bad", payloads={build.wow.ekey: bad})
    with pytest.raises((StoreError, FormatError)):
        run_build(root, client)
    assert (root / ".scuffle/clients/wowf/state.json").read_bytes() == before_state
    assert (root / ".build.info").read_bytes() == before_info
    assert (root / "_forever_/Wow.exe").read_bytes() == old.wow.decoded
    with CascStore(root) as store:
        assert not store.has(build.wow.ekey)
    assert run_build(root, FixtureCDN(build, tmp_path / "retry"))["complete"]


@pytest.mark.parametrize("name", ["../escape.exe", "/tmp/escape.exe", "C:\\escape.exe", "nested/../../escape.exe"])
def test_unsafe_install_manifest_path_is_rejected_before_activation(tmp_path, name):
    root, build = tmp_path / "install", SyntheticBuild(executable_path=name)
    with pytest.raises(UpdateError, match="Unsafe installation path"):
        run_build(root, FixtureCDN(build, tmp_path / "cache"))
    assert installed_state(root) is None
    assert not (root / ".build.info").exists()
    assert not (tmp_path / "escape.exe").exists()


@pytest.mark.parametrize("link_name", ["_forever_", "_forever_/INTERFACE"])
def test_activation_refuses_symlink_that_escapes_install_directory(tmp_path, link_name):
    root, build = tmp_path / "install", SyntheticBuild()
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "client.txt"
    sentinel.write_bytes(b"user file")
    with updater_for(root, FixtureCDN(build, tmp_path / "cache")) as updater:
        updater.prepare()
        updater.transfer()
        link = root / link_name
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(outside, target_is_directory=True)
        with pytest.raises(UpdateError, match="[Ss]ymbolic|[Ss]ymlink|escapes"):
            updater.activate()
    assert sentinel.read_bytes() == b"user file"
    assert not (outside / "Wow.exe").exists()
    assert installed_state(root) is None


@pytest.mark.parametrize("directory", ["Data", "Data/data", "Data/config", ".scuffle",
                                        ".scuffle/metadata", ".scuffle/clients/wowf/staging", "_forever_"])
def test_managed_directory_symlinks_are_rejected_before_external_writes(tmp_path, directory):
    root, outside = tmp_path / "install", tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "user.txt"
    sentinel.write_bytes(b"external user data")
    with install_lock(root, create=True):
        pass
    link = root / directory
    if link.exists():
        link.rename(tmp_path / "original updater state")
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(UpdateError, match="symbolic link"):
        with install_lock(root):
            pytest.fail("an escaping managed directory was accepted")
    assert list(outside.iterdir()) == [sentinel]
    assert sentinel.read_bytes() == b"external user data"


def test_install_refuses_to_adopt_a_user_directory(tmp_path):
    root = tmp_path / "existing"
    root.mkdir()
    original = root / "user.txt"
    original.write_bytes(b"must survive")
    with pytest.raises(UpdateError, match="empty folder"):
        with install_lock(root, create=True):
            pytest.fail("unowned directory was locked for installation")
    assert list(root.iterdir()) == [original]
    assert original.read_bytes() == b"must survive"


def test_seed_install_reads_verified_objects_without_changing_source(tmp_path):
    build = SyntheticBuild()
    seed = tmp_path / "seed"
    with CascStore(seed) as store:
        for key, payload in build.objects.items():
            store.put(key, payload)
        store.publish()
    before = {str(path.relative_to(seed)): path.read_bytes()
              for path in seed.rglob("*") if path.is_file()}
    client = FixtureCDN(build, tmp_path / "cache")
    root = tmp_path / "fresh"
    result = run_build(root, client, seed_from=seed)
    assert result["complete"] and result["downloaded_objects"] == 0
    assert result["seeded_objects"] == len(build.objects) - 3
    assert not client.metadata_keys and not client.fetched_keys
    after = {str(path.relative_to(seed)): path.read_bytes()
             for path in seed.rglob("*") if path.is_file()}
    assert after == before
    assert (root / "_forever_/Wow.exe").read_bytes() == build.wow.decoded


def seed_store(folder, build, *, without=()):
    """An installation to import from that holds the build's objects."""
    with CascStore(folder) as store:
        for key, payload in build.objects.items():
            if key not in without:
                store.put(key, payload)
        store.publish()
    return folder


@pytest.mark.parametrize("damage", ["damaged", "linked"])
def test_an_unusable_group_index_of_the_seed_comes_from_the_cdn(tmp_path, damage):
    key, index = index_file([(b"\x11" * 16, 27, 123)], offsets=6)
    build = SyntheticBuild(archive_group=(key, index))
    seed = seed_store(tmp_path / "seed", build, without=[build.common.ekey])
    (seed / "Data/indices").mkdir()
    found = seed / "Data/indices" / (key + ".index")
    if damage == "linked":
        (tmp_path / "elsewhere.index").write_bytes(index)
        found.symlink_to(tmp_path / "elsewhere.index")
    else:
        found.write_bytes(bytes(len(index)))
    with public_fixture_server(build) as (origin, requests):
        with CDNClient(tmp_path / "cache", "eu", "wowf", metadata_base=origin, allow_http=True,
                       workers=2, retries=1, timeout=2) as client:
            result = run_build(tmp_path / "fresh", client, seed_from=seed)
    assert result["complete"] and result["downloaded_objects"] == 1
    assert [path for path, _ in requests if path.endswith(".index")] == [f"/tpr/wow/data/{key[:2]}/{key[2:4]}/{key}.index"]


@pytest.mark.parametrize("refused", ["encoding", "common"])
def test_a_full_disk_ends_an_import_at_the_first_object_it_refuses(tmp_path, monkeypatch, refused):
    build = SyntheticBuild()
    seed = seed_store(tmp_path / "seed", build)
    client = FixtureCDN(build, tmp_path / "cache")
    put, failed = CascStore.put, []
    def full_disk(store, key, source, **kwargs):
        if failed or key == getattr(build, refused).ekey:
            failed.append(key)
            raise OSError(errno.ENOSPC, "No space left on device")
        put(store, key, source, **kwargs)
    monkeypatch.setattr(CascStore, "put", full_disk)
    with pytest.raises(OSError, match="No space left"):
        run_build(tmp_path / "fresh", client, seed_from=seed)
    # Neither the rest of the source was read nor the CDN asked for what the disk cannot take.
    assert len(failed) == 1 and not client.metadata_keys and not client.fetched_keys


def test_a_full_disk_ends_an_import_at_a_manifest_that_does_not_fit_beside_the_store(tmp_path, monkeypatch):
    import scuffle.library as module
    build = SyntheticBuild()
    seed = seed_store(tmp_path / "seed", build)
    client = FixtureCDN(build, tmp_path / "cache")
    with updater_for(tmp_path / "fresh", client, seed_from=seed) as updater:
        write = module.atomic_bytes
        def full_disk(path, value):
            if path.suffix == ".blte":
                raise OSError(errno.ENOSPC, "No space left on device", str(path))
            write(path, value)
        monkeypatch.setattr(module, "atomic_bytes", full_disk)
        with pytest.raises(OSError, match="No space left"):
            updater.run()
        assert updater.store.has(build.encoding.ekey)
    assert not client.metadata_keys and not client.fetched_keys


@pytest.mark.parametrize("stored", [False, True])
def test_a_manifest_is_never_written_through_a_link(tmp_path, stored):
    root, build = tmp_path / "install", SyntheticBuild()
    seed = seed_store(tmp_path / "seed", build)
    client = FixtureCDN(build, tmp_path / "cache")
    if stored:
        run_build(root, client, seed_from=seed)
    (seed / "notes.txt").write_bytes(b"theirs")
    with updater_for(root, client, seed_from=seed) as updater:
        link = updater.metadata / (build.encoding.ekey.hex() + ".blte")
        for path in (link, link.with_suffix(".decoded")):
            path.unlink(missing_ok=True)
        try:
            link.symlink_to(seed / "notes.txt")
        except OSError:
            pytest.skip("Links cannot be made here")
        updater.run()
    assert (seed / "notes.txt").read_bytes() == b"theirs"
    assert link.read_bytes() == build.encoding.encoded


def test_a_manifest_cut_short_by_a_power_loss_is_extracted_again(tmp_path):
    root, build = tmp_path / "install", SyntheticBuild()
    seed = seed_store(tmp_path / "seed", build)
    run_build(root, FixtureCDN(build, tmp_path / "first"), seed_from=seed)
    # The store synced its segments. These copies beside it reached the drive only in part.
    for obj in (build.encoding, build.install, build.download):
        encoded = root / ".scuffle/metadata" / (obj.ekey.hex() + ".blte")
        encoded.write_bytes(obj.encoded[:-1])
        encoded.with_suffix(".decoded").write_bytes(b"")
    client = FixtureCDN(build, tmp_path / "again")
    assert run_build(root, client)["complete"]
    assert not client.metadata_keys and not client.fetched_keys


def test_second_updater_cannot_take_the_install_lock(tmp_path):
    root = tmp_path / "install"
    with install_lock(root, create=True):
        with pytest.raises(UpdateError, match="Another Scuffle"):
            with install_lock(root):
                pytest.fail("a second updater acquired the lock")


@pytest.mark.parametrize("damage", ["bad_file", "missing_file", "missing_object", "bad_object"])
def test_verify_reports_damaged_files_and_missing_or_corrupt_content(tmp_path, damage):
    root, build = tmp_path / "install", SyntheticBuild()
    run_build(root, FixtureCDN(build, tmp_path / "cache"))
    executable = root / "_forever_/Wow.exe"
    if damage == "bad_file":
        original = executable.read_bytes()
        executable.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    elif damage == "missing_file":
        executable.unlink()
    elif damage == "missing_object":
        with sqlite3.connect(root / ".scuffle/store.sqlite") as db:
            db.execute("DELETE FROM objects WHERE ekey=?", (build.common.ekey,))
    else:
        with CascStore(root) as store:
            location = dict(store.iter_entries())[build.common.ekey]
            segment = store.data_dir / location.archive
        with segment.open("r+b") as stream:
            stream.seek(location.offset + SPAN_HEADER_SIZE + len(build.common.encoded) - 1)
            last = stream.read(1)
            assert last
            stream.seek(-1, 1)
            stream.write(bytes([last[0] ^ 1]))
    with updater_for(root, FixtureCDN(build, tmp_path / "verify")) as updater:
        result = updater.verify()
    assert result["ok"] is False
    assert result["verified_objects"] == len(build.objects)
    if damage.endswith("file"):
        assert any(error.get("path") == "Wow.exe" for error in result["errors"])
    else:
        assert any(error.get("ekey") == build.common.ekey.hex() for error in result["errors"])


@pytest.mark.parametrize("object_name", ["common", "wow", "encoding"])
def test_invalidated_corrupt_object_is_reacquired_and_published_by_updater(tmp_path, object_name):
    root, build = tmp_path / "install", SyntheticBuild()
    run_build(root, FixtureCDN(build, tmp_path / "first"))
    broken = getattr(build, object_name)
    old_location, damaged_bytes = corrupt_stored_object(root, broken.ekey)
    client = FixtureCDN(build, tmp_path / "repair")
    with updater_for(root, client) as updater:
        before = dict(updater.store.iter_entries())
        report = updater.verify()
        assert report["ok"] is False
        assert [error["ekey"] for error in report["errors"]] == [broken.ekey.hex()]
        updater.store.invalidate(broken.ekey)
        assert not updater.store.has(broken.ekey)
        result = updater.run()
        after = dict(updater.store.iter_entries())
        assert after[broken.ekey] != old_location
        assert all(after[key] == location for key, location in before.items() if key != broken.ekey)
        assert updater.store.verify(broken.ekey)
        assert updater.verify()["ok"]
    assert result["complete"] and not (root / ".scuffle/clients/wowf/pending.json").exists()
    assert client.metadata_keys + client.fetched_keys == [broken.ekey]
    assert (root / "Data/data" / old_location.archive).read_bytes().startswith(damaged_bytes)
    with CascSource(root) as published:
        assert published.read(broken.ekey) == broken.encoded
        assert published.read(build.common.ekey) == build.common.encoded


@pytest.mark.parametrize("artifact", ["build_info", "build_config", "cdn_config", "published_index", "flavor_info"])
@pytest.mark.parametrize("damage", ["missing", "corrupted"])
def test_verify_detects_damaged_activation_metadata_and_indexes(tmp_path, artifact, damage):
    root, build = tmp_path / "install", SyntheticBuild()
    run_build(root, FixtureCDN(build, tmp_path / "first"))
    path, _ = damage_activation_artifact(root, build, artifact, damage)
    damaged_bytes = path.read_bytes() if path.exists() else None
    with updater_for(root, FixtureCDN(build, tmp_path / "verify")) as updater:
        for deep in [True, False]:
            result = updater.verify(deep=deep)
            assert result["ok"] is False
            assert result["verified_objects"] == len(build.objects)
            if artifact == "published_index":
                assert any("index" in error["error"].lower() for error in result["errors"])
            else:
                assert any(error.get("path") == path.relative_to(root).as_posix() for error in result["errors"])
    assert (path.read_bytes() if path.exists() else None) == damaged_bytes


def test_game_running_detects_windows_executable_argument_by_process_working_directory(tmp_path):
    root, unrelated = tmp_path / "install", tmp_path / "unrelated"
    game = root / "_forever_"
    game.mkdir(parents=True)
    (unrelated / "_forever_").mkdir(parents=True)
    for folder in (root, unrelated):
        (folder / ".scuffle/clients/wowf").mkdir(parents=True)
        (folder / ".scuffle/clients/wowf/state.json").write_text(json.dumps(client_record()))
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)",
         r"S:\wow-forever-native\_forever_\Wow.exe"],
        cwd=game,
    )
    try:
        assert process.poll() is None
        command = Path(f'/proc/{process.pid}/cmdline')
        try:
            visible = command in Path('/proc').glob('[0-9]*/cmdline')
            matching = b'Wow.exe' in command.read_bytes()
            working_directory = (command.parent / 'cwd').resolve() == game
        except OSError:
            visible = matching = working_directory = False
        if not (visible and matching and working_directory):
            pytest.skip('The build sandbox does not expose the child process through /proc')
        assert game_running(root) is True
        assert game_running(unrelated) is False
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


@pytest.mark.parametrize("region, locale", [("eu", "enUS"), ("us", "deDE")])
def test_first_install_sets_selected_region_and_locale_preferences(tmp_path, region, locale):
    root = tmp_path / "install"
    build = SyntheticBuild(region=region, locale=locale)
    result = run_build(root, FixtureCDN(build, tmp_path / "cache"), region=region, locale=locale)
    preferences = root / "_forever_/WTF/Config.wtf"
    assert result["complete"]
    assert preferences.read_text().splitlines() == [
        f'SET portal "{region.upper()}"',
        f'SET textLocale "{locale}"',
        f'SET audioLocale "{locale}"',
    ]
    assert installed_state(root)["region"] == region
    assert installed_state(root)["locale"] == locale


@pytest.mark.parametrize("existing", [b'SET portal "EU"\nSET textLocale "frFR"\nSET gxWindow "1"\n', b""])
def test_first_activation_preserves_preexisting_preferences_exactly(tmp_path, existing):
    root = tmp_path / "install"
    build = SyntheticBuild(region="us", locale="deDE")
    with updater_for(root, FixtureCDN(build, tmp_path / "cache"), region="us", locale="deDE") as updater:
        updater.prepare()
        updater.transfer()
        preferences = root / "_forever_/WTF/Config.wtf"
        preferences.parent.mkdir(parents=True, exist_ok=True)
        preferences.write_bytes(existing)
        original_mtime = preferences.stat().st_mtime_ns
        assert updater.activate()["complete"]
        assert preferences.read_bytes() == existing
        assert preferences.stat().st_mtime_ns == original_mtime


@pytest.mark.parametrize("source", ["version", "shared", "version_precedence"])
def test_effective_runtime_keyring_is_copied_selected_and_verified(tmp_path, source):
    first = b"keyring = 000102030405060708090a0b0c0d0e0f\n"
    second = b"keyring = 101112131415161718191a1b1c1d1e1f\n"
    build = SyntheticBuild(
        version_keyring=first if source != "shared" else None,
        shared_keyring=second if source != "version" else None,
    )
    expected = second if source == "shared" else first
    key = md5(expected).hex()
    root = tmp_path / "install"
    client = FixtureCDN(build, tmp_path / "cache")
    result = run_build(root, client)
    assert result["keyring"] == key and installed_state(root)["keyring"] == key
    assert (root / "Data/config" / key[:2] / key[2:4] / key).read_bytes() == expected
    assert key in client.config_keys
    row, = parse_psv((root / ".build.info").read_bytes())
    assert row["KeyRing"] == key
    if source == "version_precedence":
        assert build.shared_keyring != key
        assert build.shared_keyring not in client.config_keys
    with updater_for(root, FixtureCDN(build, tmp_path / "verify")) as updater:
        assert updater.verify()["ok"]
    assert result["objects"] == len(build.objects)


def test_real_cdn_shared_keyring_install_uses_runtime_metadata_without_changing_product(tmp_path):
    keyring = b"keyring = 000102030405060708090a0b0c0d0e0f\n"
    build = SyntheticBuild(shared_keyring=keyring)
    root = tmp_path / "install"
    with public_fixture_server(build) as (origin, requests):
        with CDNClient(tmp_path / "cache", "eu", "wowf", metadata_base=origin, allow_http=True,
                       workers=2, retries=1, timeout=2) as client:
            result = run_build(root, client)
            assert client.product == "wowf" and client.version == build.version
    key = md5(keyring).hex()
    assert result["keyring"] == key and result["version_record"]["KeyRing"] == ""
    assert (root / "Data/config" / key[:2] / key[2:4] / key).read_bytes() == keyring
    row, = parse_psv((root / ".build.info").read_bytes())
    assert row["KeyRing"] == key
    assert any(path == "/wow/versions" for path, _ in requests)
    assert any(path == f"/tpr/wow/config/{key[:2]}/{key[2:4]}/{key}" for path, _ in requests)
    for _, headers in requests:
        assert not {"authorization", "cookie", "proxy-authorization"} & {name.lower() for name in headers}
    with updater_for(root, FixtureCDN(build, tmp_path / "verify")) as updater:
        assert updater.verify()["ok"]


def test_two_clients_share_one_store_and_each_gets_its_folder_and_build_row(tmp_path):
    root = tmp_path / "install"
    forever = SyntheticBuild(changed=b"forever content")
    retail = SyntheticBuild("0.0.2.2", changed=b"retail content", product="wow", folder="_retail_")
    run_build(root, FixtureCDN(forever, tmp_path / "forever-cache"))
    retail_cdn = FixtureCDN(retail, tmp_path / "retail-cache")
    run_build(root, retail_cdn, product="wow")

    # Content both builds need is stored once and not fetched again.
    assert retail.common.ekey == forever.common.ekey
    assert forever.common.ekey not in retail_cdn.fetched_keys
    assert (root / "_forever_/Wow.exe").read_bytes() == forever.wow.decoded
    assert (root / "_retail_/Wow.exe").read_bytes() == retail.wow.decoded
    assert (root / "_retail_/.flavor.info").read_bytes() == b"Product Flavor!STRING:0\nwow\n"
    rows = [line.split("|") for line in (root / ".build.info").read_text().splitlines()[1:]]
    assert sorted((row[-1], row[2]) for row in rows) == sorted(
        [("wow", retail.version["BuildConfig"]), ("wowf", forever.version["BuildConfig"])])
    assert Library(root).installed() == ["wow", "wowf"]
    for product, build in [("wowf", forever), ("wow", retail)]:
        with updater_for(root, FixtureCDN(build, tmp_path / f"verify-{product}"), product=product) as updater:
            assert updater.verify()["ok"] is True


def test_wowupdater_installation_is_adopted_in_place(tmp_path):
    root, build = tmp_path / "install", SyntheticBuild()
    run_build(root, FixtureCDN(build, tmp_path / "cache"))
    # Recreate the single-client wowupdater layout the real installation uses.
    state_dir, client = root / ".scuffle", root / ".scuffle/clients/wowf"
    old_state = json.loads((client / "state.json").read_text())
    old_state.pop("folder")
    old_state["executable"] = str(root / "_forever_/Wow.exe")
    for name in ["plan.sqlite", "plan.sqlite-wal", "plan.sqlite-shm"]:
        if (client / name).exists():
            (client / name).rename(state_dir / name)
    (state_dir / "state.json").write_text(json.dumps(old_state))
    (state_dir / "identity.json").write_text(json.dumps({"format": 1, "product": "wowf"}))
    for leftover in [client / "state.json", state_dir / "library.lock"]:
        leftover.unlink(missing_ok=True)
    client.rmdir(); client.parent.rmdir()
    state_dir.rename(root / ".wowupdater")

    library = Library.migrate_wowupdater(root)
    assert library.installed() == ["wowf"] and library.state("wowf")["folder"] == "_forever_"
    assert not (root / ".wowupdater").exists()
    with updater_for(root, FixtureCDN(build, tmp_path / "verify")) as updater:
        assert updater.verify()["ok"] is True


def test_cleanup_forgets_only_content_no_installed_client_needs(tmp_path, monkeypatch):
    import scuffle.ngdp.store as store_module
    # Small segments, so the old build's content fills segments of its own.
    monkeypatch.setattr(store_module, "SEGMENT_SIZE", 4096)
    root = tmp_path / "install"
    old = SyntheticBuild(changed=b"forever one " * 8)
    retail = SyntheticBuild("0.0.2.2", changed=b"retail content", product="wow", folder="_retail_")
    new = SyntheticBuild("0.0.1.2", changed=b"forever two " * 8)
    run_build(root, FixtureCDN(old, tmp_path / "old"))
    run_build(root, FixtureCDN(retail, tmp_path / "retail"), product="wow")
    run_build(root, FixtureCDN(new, tmp_path / "new"))
    library = Library(root)
    with library.locked():
        result = library.cleanup(threshold=0.0)
    assert result["forgotten_objects"] > 0 and result["deleted_segments"] > 0
    with CascStore(root) as store:
        kept = {key for key, _ in store.iter_entries()}
    for obj in [old.changed, old.wow]:
        assert obj.ekey not in kept
    for obj in [new.changed, new.wow, retail.changed, retail.common]:
        assert obj.ekey in kept
    for product, build in [("wowf", new), ("wow", retail)]:
        with updater_for(root, FixtureCDN(build, tmp_path / f"verify-{product}"), product=product) as updater:
            assert updater.verify()["ok"] is True


def test_cleanup_waits_for_an_unfinished_update_of_an_installed_client(tmp_path):
    root, old = tmp_path / "install", SyntheticBuild()
    run_build(root, FixtureCDN(old, tmp_path / "old"))
    with updater_for(root, FixtureCDN(SyntheticBuild("0.0.1.2", changed=b"next"), tmp_path / "new")) as updater:
        updater.prepare()
    library = Library(root)
    with library.locked():
        with pytest.raises(UpdateError, match="Finish the Forever update"):
            library.cleanup()


def test_download_manager_pauses_and_resumes_without_fetching_twice(tmp_path):
    import time
    from scuffle.downloads import DONE, PAUSED, DownloadManager
    from scuffle.settings import Settings

    root, build = tmp_path / "install", SyntheticBuild()
    fetched = []
    manager = None

    class PausingCDN(FixtureCDN):
        def fetch_many(self, entries, *, as_bytes=False, **kwargs):
            for entry, payload in super().fetch_many(entries, as_bytes=as_bytes, **kwargs):
                fetched.append(entry.ekey)
                if len(fetched) == 1:
                    manager.pause("wowf")   # what the Pause button does
                yield entry, payload

    def wait_for(status):
        deadline = time.monotonic() + 20
        while manager.job("wowf").status != status:
            assert time.monotonic() < deadline, manager.job("wowf")
            time.sleep(0.02)

    manager = DownloadManager(Settings(root=str(root)), Library(root),
                              client_factory=lambda code, region: PausingCDN(build, tmp_path / "cache"))
    manager.enqueue("wowf", "install")
    wait_for(PAUSED)
    assert installed_state(root) is None
    manager.enqueue("wowf", "install")
    wait_for(DONE)
    assert installed_state(root)["version"] == build.version["VersionsName"]
    assert len(fetched) == len(set(fetched))


def test_repair_job_fetches_damaged_content_again_after_a_failed_check(tmp_path):
    import time
    from scuffle.downloads import DONE, FAILED, DownloadManager
    from scuffle.settings import Settings

    root, build = tmp_path / "install", SyntheticBuild()
    run_build(root, FixtureCDN(build, tmp_path / "first"))
    corrupt_stored_object(root, build.common.ekey)
    manager = DownloadManager(Settings(root=str(root)), Library(root),
                              client_factory=lambda code, region: FixtureCDN(build, tmp_path / "cache"))

    def finish(kind):
        manager.enqueue("wowf", kind)
        deadline = time.monotonic() + 20
        while manager.job("wowf").status not in {DONE, FAILED}:
            assert time.monotonic() < deadline, manager.job("wowf")
            time.sleep(0.02)
        return manager.job("wowf")

    checked = finish("verify")
    assert checked.status == FAILED and "Repair" in checked.error
    assert finish("repair").status == DONE
    assert finish("verify").status == DONE


def test_pausing_everything_never_starts_a_waiting_download(tmp_path):
    import threading, time
    from scuffle.downloads import PAUSED, DownloadManager
    from scuffle.settings import Settings

    root, build = tmp_path / "install", SyntheticBuild()
    started, release = [], threading.Event()

    class SlowCDN(FixtureCDN):
        def fetch_many(self, entries, *, as_bytes=False, **kwargs):
            for item in super().fetch_many(entries, as_bytes=as_bytes, **kwargs):
                release.wait(5)
                yield item

    manager = DownloadManager(Settings(root=str(root)), Library(root),
                              client_factory=lambda code, region: SlowCDN(build, tmp_path / f"cache-{code}"))
    manager.listeners.append(lambda job: job.status == "running" and started.append(job.client))
    manager.enqueue("wowf", "install")
    manager.enqueue("wow", "install")
    deadline = time.monotonic() + 10
    while not manager.busy():
        assert time.monotonic() < deadline
        time.sleep(0.01)
    manager.pause_all()
    release.set()
    while manager.busy():
        assert time.monotonic() < deadline
        time.sleep(0.01)
    time.sleep(0.2)
    assert "wow" not in started and "wowf" in started
    assert {job.client: job.status for job in manager.jobs} == {"wowf": PAUSED, "wow": PAUSED}


def test_progress_counts_only_stored_objects_while_arriving_bytes_drive_the_rate(tmp_path, monkeypatch):
    monkeypatch.setattr(LibraryUpdater, "emit", lambda self, stage, force=False, **fields:   # no event is throttled
                        self.progress({"client": self.code, "stage": stage, **fields}))
    class ArrivesThenStops(FixtureCDN):
        def fetch_many(self, entries, *, as_bytes=False, progress=None, **kwargs):
            entries = list(entries)
            progress(sum(entry.encoded_size for entry in entries))    # everything arrived, none verified yet
            raise KeyboardInterrupt
            yield

    events = []
    with pytest.raises(KeyboardInterrupt):
        run_build(tmp_path / "install", ArrivesThenStops(SyntheticBuild(), tmp_path / "cdn"), progress=events.append)
    downloading = [event for event in events if event["stage"] == "downloading"]
    assert downloading and all(event["bytes"] == downloading[0]["bytes"] for event in downloading)
    assert max(event.get("received", 0) for event in downloading) == downloading[0]["total_bytes"]


def test_a_test_build_starts_and_is_found_running_by_its_own_executable(tmp_path, monkeypatch):
    # PTRs ship WowT.exe and betas WowB.exe. Neither has a Wow.exe to start.
    from scuffle import system
    root = tmp_path / "install"
    run_build(root, FixtureCDN(SyntheticBuild(executable_path="WowT.exe"), tmp_path / "cache"))
    library = Library(root)
    assert library.executable("wowf") == library.root / "_forever_/WowT.exe"
    assert library.executable("wowf").is_file()
    # The process list as Wine shows it, so the check does not depend on what /proc exposes here.
    game = [(4242, f"C:\\windows\\system32\\start.exe {library.root / '_forever_/WowT.exe'}", str(tmp_path))]
    monkeypatch.setattr(system, "running_executables", lambda: game)
    assert library.running("wowf") is True
    monkeypatch.setattr(system, "running_executables", lambda: [(4243, "python3 -c pass", str(tmp_path))])
    assert library.running("wowf") is False


def test_a_product_naming_another_clients_folder_is_not_installed_over_it(tmp_path):
    root = tmp_path / "install"
    forever = SyntheticBuild(changed=b"forever content")
    run_build(root, FixtureCDN(forever, tmp_path / "forever-cache"))
    event = SyntheticBuild("0.0.2.2", changed=b"event content", product="wowe1", folder="_forever_")
    with pytest.raises(UpdateError, match="_forever_, which Forever already uses"):
        run_build(root, FixtureCDN(event, tmp_path / "event-cache"), product="wowe1")
    assert (root / "_forever_/Wow.exe").read_bytes() == forever.wow.decoded
    assert Library(root).installed() == ["wowf"]


def test_a_client_installed_from_discovery_is_listed_by_the_library(tmp_path):
    root = tmp_path / "install"
    run_build(root, FixtureCDN(SyntheticBuild(), tmp_path / "cache"))
    clients = root / ".scuffle/clients"
    (clients / "wowe1").mkdir()
    (clients / "wowe1/state.json").write_text(json.dumps(client_record("wowe1", "_event_")))
    (clients / "not-a-product").mkdir()
    (clients / "not-a-product/state.json").write_text("{}")
    assert Library(root).installed() == ["wowe1", "wowf"]


@pytest.mark.parametrize("record", [{"phase": "downloading"}, {"phase": "act"}, {}, {"phase": "preparing", "replacing": 1}])
def test_an_unfinished_update_reserves_the_folder_it_moves_into(tmp_path, record):
    root = tmp_path / "install"
    run_build(root, FixtureCDN(SyntheticBuild(changed=b"forever content"), tmp_path / "forever-cache"))
    # Forever is installed and has an unfinished update that targets another folder.
    pending = root / ".scuffle/clients/wowf/pending.json"
    pending.write_text(json.dumps(record | {"folder": "_moved_"}))
    event = SyntheticBuild("0.0.2.2", changed=b"event content", product="wowe1", folder="_moved_")
    with pytest.raises(UpdateError, match="_moved_, which Forever already uses"):
        run_build(root, FixtureCDN(event, tmp_path / "event-cache"), product="wowe1")


@pytest.fixture
def uninstall_pair(tmp_path):
    root = tmp_path / 'uninstall-library'
    forever = SyntheticBuild()
    retail = SyntheticBuild('0.0.2.2', changed=b'retail only', product='wow', folder='_retail_')
    run_build(root, FixtureCDN(forever, tmp_path / 'forever-cache'))
    run_build(root, FixtureCDN(retail, tmp_path / 'retail-cache'), product='wow')
    return Library(root), forever, retail


def test_uninstall_removes_only_selected_client_and_unused_content(uninstall_pair, tmp_path):
    library, forever, retail = uninstall_pair
    other_state = library.state('wow')
    other_files = {p.relative_to(library.root): p.read_bytes()
                   for p in (library.root / '_retail_').rglob('*') if p.is_file()}
    with library.locked():
        result = library.uninstall('wowf', keep_settings=False)
    assert not (library.root / '_forever_').exists()
    assert not library.client_dir('wowf').exists()
    assert library.installed() == ['wow'] and library.state('wowf') is None
    assert library.state('wow') == other_state
    assert all((library.root / path).read_bytes() == data for path, data in other_files.items())
    assert result['uninstalled'] == 'wowf' and result['cleanup']['forgotten_objects'] > 0
    rows = parse_psv((library.root / '.build.info').read_bytes())
    assert [row['Product'] for row in rows] == ['wow']
    with CascStore(library.root) as store:
        assert not store.has(forever.changed.ekey)
        assert store.has(retail.changed.ekey) and store.has(forever.common.ekey)
    with updater_for(library.root, FixtureCDN(retail, tmp_path / 'verify'), product='wow') as updater:
        assert updater.verify()['ok']


@pytest.mark.parametrize('keep', [True, False])
def test_uninstall_settings_backup_preserves_user_files(uninstall_pair, keep):
    library, _, _ = uninstall_pair
    game = library.root / '_forever_'
    (game / 'WTF' / 'account.wtf').write_bytes(b'personal settings')
    # Windows paths are case insensitive; Linux users can have either spelling.
    (game / 'Interface').mkdir(exist_ok=True)
    (game / 'Interface' / 'addon.lua').write_bytes(b'personal addon')
    (game / 'other-user-file').write_bytes(b'delete with game')
    with library.locked():
        result = library.uninstall('wowf', keep_settings=keep)
    assert not game.exists()
    backups = list(library.root.glob('Scuffle-backup-wowf-*'))
    if keep:
        assert len(backups) == 1 and result['backup'] == str(backups[0])
        assert (backups[0] / 'WTF/account.wtf').read_bytes() == b'personal settings'
        assert (backups[0] / 'Interface/addon.lua').read_bytes() == b'personal addon'
        assert not (backups[0] / 'other-user-file').exists()
    else:
        assert not backups and result['backup'] == ''


@pytest.mark.parametrize('blocker', ['running', 'pending', 'empty_pending', 'job'])
def test_uninstall_refuses_busy_client_without_changing_files(uninstall_pair, monkeypatch, blocker):
    from scuffle.library import atomic_json
    library, _, _ = uninstall_pair
    if blocker == 'running':
        monkeypatch.setattr(library, 'running', lambda code: code == 'wowf')
    elif blocker in {'pending', 'empty_pending'}:
        atomic_json(library.client_dir('wowf') / 'pending.json', {} if blocker == 'empty_pending' else {'phase': 'preparing'})
    else:
        monkeypatch.setattr(library, 'has_download_job', lambda code: code == 'wowf')
    before = (library.root / '.build.info').read_bytes()
    with library.locked(), pytest.raises(UpdateError, match='Close|unfinished update|download job'):
        library.uninstall('wowf')
    assert library.state('wowf') and (library.root / '_forever_/Wow.exe').is_file()
    assert (library.root / '.build.info').read_bytes() == before
    assert not library.uninstall_record.exists()


@pytest.mark.parametrize('location', ['game', 'settings', 'state', 'build_info', 'store', 'nested_file',
                                      'lock', 'identity', 'record', 'client_state'])
def test_uninstall_refuses_symlinks_without_touching_the_target(uninstall_pair, tmp_path, location):
    import shutil
    library, _, _ = uninstall_pair
    outside = tmp_path / 'outside'
    outside.mkdir()
    sentinel = outside / 'keep'
    sentinel.write_bytes(b'never touch')
    targets = {'game': library.root / '_forever_', 'settings': library.root / '_forever_/WTF',
               'state': library.client_dir('wowf'), 'build_info': library.root / '.build.info',
               'store': library.root / 'Data/data', 'nested_file': library.root / '_forever_/Wow.exe',
               'lock': library.state_dir / 'library.lock', 'identity': library.state_dir / 'identity.json',
               'record': library.uninstall_record, 'client_state': library.client_dir('wowf') / 'state.json'}
    path = targets[location]
    if path.is_dir():
        shutil.rmtree(path)
        path.symlink_to(outside, target_is_directory=True)
    else:
        path.unlink(missing_ok=True)
        path.symlink_to(sentinel)
    with pytest.raises(UpdateError, match='symbolic link'):
        with library.locked():
            library.uninstall('wowf')
    assert sentinel.read_bytes() == b'never touch'
    assert path.is_symlink()
    if location != 'record':
        assert not library.uninstall_record.exists()


@pytest.mark.parametrize('folder', ['../outside', 'absolute', 'Data', '.scuffle', '_RETAIL_', '_retail_'])
def test_uninstall_refuses_unsafe_or_other_client_folder(uninstall_pair, folder):
    from scuffle.library import atomic_json
    library, _, _ = uninstall_pair
    outside = library.root.parent / 'outside'
    outside.mkdir()
    (outside / 'keep').write_bytes(b'outside user file')
    if folder == 'absolute':
        folder = str(outside)
    state = library.state('wowf')
    state['folder'] = folder
    atomic_json(library.client_dir('wowf') / 'state.json', state)
    other = (library.root / '_retail_/Wow.exe').read_bytes()
    with library.locked(), pytest.raises(UpdateError):
        library.uninstall('wowf')
    assert (library.root / '_retail_/Wow.exe').read_bytes() == other
    assert (outside / 'keep').read_bytes() == b'outside user file'
    assert library.state('wowf') and not library.uninstall_record.exists()


@pytest.mark.parametrize('point', ['rename', 'backup', 'state_move', 'build_info'])
def test_uninstall_interruption_recovers_on_next_start(uninstall_pair, monkeypatch, point):
    import scuffle.library as module
    library, _, _ = uninstall_pair
    original_rename = module.os.rename
    def rename(source, destination):
        if (point == 'rename' or (point == 'backup' and Path(source).name.casefold() == 'wtf')
                or (point == 'state_move' and Path(source).name == 'wowf')):
            raise OSError('simulated crash')
        original_rename(source, destination)
    def fail(*args, **kwargs):
        raise OSError('simulated crash')
    with monkeypatch.context() as patch:
        patch.setattr(module.os, 'rename', rename)
        if point == 'build_info':
            patch.setattr(library, 'write_build_info', fail)
        with library.locked(), pytest.raises(OSError, match='simulated crash'):
            library.uninstall('wowf')
    restarted = Library(library.root)
    assert restarted.state('wowf') is None and restarted.installed() == ['wow']
    assert restarted.uninstall_record.is_file()
    with restarted.locked():
        pass
    assert not restarted.uninstall_record.exists()
    assert not restarted.client_dir('wowf').exists()
    assert not (library.root / '_forever_').exists()
    assert not list(library.root.glob('.scuffle-trash-*'))
    backups = list(library.root.glob('Scuffle-backup-wowf-*'))
    assert len(backups) == 1 and (backups[0] / 'WTF/Config.wtf').is_file()
    assert (library.root / '_retail_/Wow.exe').is_file()
    assert [row['Product'] for row in parse_psv((library.root / '.build.info').read_bytes())] == ['wow']


@pytest.mark.parametrize('point', ['trash_delete', 'cleanup'])
def test_a_file_that_cannot_be_deleted_never_blocks_the_library(uninstall_pair, monkeypatch, point):
    import scuffle.library as module
    library, _, _ = uninstall_pair
    original_rmtree = module.shutil.rmtree
    def rmtree(path, *args, **kwargs):
        if Path(path).name.startswith('.scuffle-trash-'):
            # Partly deleted, then a file that stays, such as one held open on Windows.
            next(p for p in Path(path).rglob('*') if p.is_file()).unlink()
            raise PermissionError('in use')
        original_rmtree(path, *args, **kwargs)
    def fail(*args, **kwargs):
        raise OSError('simulated failure')
    with monkeypatch.context() as patch:
        patch.setattr(module.shutil, 'rmtree', rmtree if point == 'trash_delete' else original_rmtree)
        if point == 'cleanup':
            patch.setattr(library, 'cleanup', fail)
        with library.locked():
            result = library.uninstall('wowf')
    assert library.state('wowf') is None and not library.uninstall_record.exists()
    assert bool(result['leftover']) == (point == 'trash_delete')
    # Other clients keep working, and the next operation removes what stayed.
    with library.locked():
        pass
    assert not list(library.root.glob('.scuffle-trash-*'))
    assert library.installed() == ['wow']


def test_uninstall_never_crosses_into_another_file_system(uninstall_pair, monkeypatch, tmp_path):
    import scuffle.library as module
    library, _, _ = uninstall_pair
    mounted = library.root / '_forever_' / 'Screenshots'
    mounted.mkdir(exist_ok=True)
    (mounted / 'precious.png').write_bytes(b'picture')
    # A bind mount of the same file system, which only the mount table shows.
    monkeypatch.setattr(module, 'mount_points', lambda: [Path('/'), mounted.resolve()])
    with library.locked(), pytest.raises(UpdateError, match='another file system'):
        library.uninstall('wowf', keep_settings=False)
    assert (mounted / 'precious.png').read_bytes() == b'picture' and library.state('wowf')
    assert not library.uninstall_record.exists()


@pytest.fixture
def interrupted_uninstall(uninstall_pair, monkeypatch):
    """Forever's uninstall, stopped when the game folder is in the trash with the settings still in it."""
    import scuffle.library as module
    library, _, _ = uninstall_pair
    rename = module.os.rename
    def crash(source, destination):
        if Path(source).name == 'WTF':
            raise OSError('simulated crash')
        rename(source, destination)
    with monkeypatch.context() as patch:
        patch.setattr(module.os, 'rename', crash)
        with library.locked(), pytest.raises(OSError, match='simulated crash'):
            library.uninstall('wowf')
    trash, = library.root.glob('.scuffle-trash-*')
    assert (trash / 'WTF/Config.wtf').is_file()
    return library, trash


@pytest.mark.parametrize('name', ['uninstall.json', 'move.json'])
def test_uninstall_trash_stays_while_a_record_cannot_be_looked_at(interrupted_uninstall, unreadable, name):
    library, trash = interrupted_uninstall
    settings = (trash / 'WTF/Config.wtf').read_bytes()
    with unreadable(library.state_dir / name), pytest.raises(OSError, match='Input/output'):
        with library.locked():
            pass
    assert (trash / 'WTF/Config.wtf').read_bytes() == settings
    with library.locked():
        pass
    backup, = library.root.glob('Scuffle-backup-wowf-*')
    assert (backup / 'WTF/Config.wtf').read_bytes() == settings and not trash.exists()


def test_uninstall_refuses_a_game_folder_that_cannot_be_looked_at(uninstall_pair, unreadable):
    library, _, _ = uninstall_pair
    with library.locked():
        with unreadable(library.root / '_forever_'), pytest.raises(OSError, match='Input/output'):
            library.uninstall('wowf')
    # Not half done, which would leave the folder behind without a client.
    assert library.state('wowf') and not library.uninstall_record.exists()


def test_cleanup_stops_at_a_client_that_cannot_be_looked_at(uninstall_pair, unreadable):
    library, _, retail = uninstall_pair
    with library.locked():
        with unreadable(library.client_dir('wow')), pytest.raises(OSError, match='Input/output'):
            library.cleanup(threshold=0.0)
    with CascStore(library.root) as store:
        assert store.has(retail.changed.ekey)


def test_a_folder_that_is_no_client_and_cannot_be_looked_at_stops_only_the_cleanup(uninstall_pair, unreadable):
    library, _, _ = uninstall_pair
    stray = library.clients_dir / 'lost'
    stray.mkdir()
    with library.locked(), unreadable(stray):
        assert library.installed() == ['wow', 'wowf']
        assert not library.settle_build_info()
        with pytest.raises(OSError, match='Input/output'):
            library.cleanup()


@pytest.mark.skipif(sys.platform == 'win32', reason='Windows needs a privilege to create links')
def test_a_client_state_that_is_a_broken_link_is_not_installed_and_stops_the_cleanup(uninstall_pair):
    library, _, _ = uninstall_pair
    state = library.client_dir('wow') / 'state.json'
    state.unlink()
    state.symlink_to(library.root / 'nowhere')
    with library.locked():
        assert library.settle_build_info()
        assert library.installed() == ['wowf']
        with pytest.raises(UpdateError, match='missing its install plan'):
            library.cleanup()
    assert [row['Product'] for row in parse_psv((library.root / '.build.info').read_bytes())] == ['wowf']


@pytest.mark.skipif(sys.platform == 'win32' or os.geteuid() == 0, reason='Needs folders this user cannot read')
def test_a_linked_client_state_that_cannot_be_looked_at_is_no_missing_client(uninstall_pair, tmp_path):
    library, _, _ = uninstall_pair
    state, elsewhere = library.client_dir('wow') / 'state.json', tmp_path / 'elsewhere'
    elsewhere.mkdir()
    state.rename(elsewhere / 'state.json')
    state.symlink_to(elsewhere / 'state.json')
    assert library.installed() == ['wow', 'wowf']
    elsewhere.chmod(0)
    try:
        with pytest.raises(PermissionError):
            library.installed()
    finally:
        elsewhere.chmod(0o700)


def test_preferences_that_cannot_be_looked_at_are_not_replaced(tmp_path, unreadable):
    root = tmp_path / 'install'
    run_build(root, FixtureCDN(SyntheticBuild(), tmp_path / 'first'))
    preferences = root / '_forever_/WTF/Config.wtf'
    preferences.write_bytes(b'the choices of the user')
    update = SyntheticBuild('0.0.1.2', changed=b'version two')
    with unreadable(preferences), pytest.raises(OSError, match='Input/output'):
        run_build(root, FixtureCDN(update, tmp_path / 'second'))
    assert preferences.read_bytes() == b'the choices of the user'


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Only Linux has this mount table')
def test_uninstall_sees_mounts_below_folders_with_any_name(monkeypatch):
    import os
    from scuffle.library import mount_points
    names = [f'/games{odd}library/_forever_/Screenshots' for odd in '\r\x0b\x0c\x1c\x85\u2028'] + ['/m\udcff', '/a b\n']
    table = b''.join(b'36 35 98:0 / %s rw - ext4 /dev/sda1 rw\n' % os.fsencode(name).replace(b' ', rb'\040').replace(b'\n', rb'\012')
                     for name in names)
    read = Path.read_bytes
    monkeypatch.setattr(Path, 'read_bytes', lambda path: table if str(path) == '/proc/self/mountinfo' else read(path))
    assert mount_points() == [Path(name) for name in names]


@pytest.mark.skipif(sys.platform == 'win32', reason='Windows deletes a file by its own attributes, not its folder\'s')
def test_uninstall_deletes_a_link_in_a_read_only_folder_and_leaves_its_target_alone(tmp_path):
    from scuffle.library import remove_tree
    outside = tmp_path / 'outside'
    outside.write_bytes(b'not ours')
    outside.chmod(0o400)
    folder = tmp_path / 'trash/read-only'
    folder.mkdir(parents=True)
    (folder / 'link').symlink_to(outside)
    folder.chmod(0o500)
    assert remove_tree(tmp_path / 'trash') and not (tmp_path / 'trash').exists()
    assert outside.stat().st_mode & 0o777 == 0o400


def test_uninstall_syncs_both_folders_of_the_client_state_it_moves(uninstall_pair, monkeypatch):
    import scuffle.library as module
    library, _, _ = uninstall_pair
    calls = []
    rename, sync = module.os.rename, module.system.sync_directory
    monkeypatch.setattr(module.os, 'rename', lambda a, b: (calls.append(Path(b).name), rename(a, b)))
    monkeypatch.setattr(module.system, 'sync_directory', lambda path: (calls.append(Path(path).name), sync(path)))
    with library.locked():
        library.uninstall('wowf')
    after = calls[calls.index('.scuffle-client') + 1:]
    assert after[0].startswith('.scuffle-trash-') and after[1] == 'clients'


def test_uninstall_syncs_what_an_attempt_that_stopped_had_moved(uninstall_pair, monkeypatch):
    import scuffle.library as module
    library, _, _ = uninstall_pair
    rename, sync, synced = module.os.rename, module.system.sync_directory, []
    def stop(source, target):
        rename(source, target)
        if Path(target).name == '.scuffle-client':
            raise OSError('simulated crash')        # everything is moved, and the last move not yet synced
    with monkeypatch.context() as patch, library.locked(), pytest.raises(OSError, match='simulated crash'):
        patch.setattr(module.os, 'rename', stop)
        library.uninstall('wowf')
    monkeypatch.setattr(module.system, 'sync_directory',
                        lambda path: (library.uninstall_record.exists() and synced.append(Path(path)), sync(path)))
    trash, = library.root.glob('.scuffle-trash-*')
    backup, = library.root.glob('Scuffle-backup-*')
    with library.locked():
        pass
    assert {backup, trash, library.clients_dir, library.root} <= set(synced)


@pytest.mark.parametrize('flavor', [False, True])
def test_uninstall_recovery_leaves_a_folder_made_in_the_old_place_since(interrupted_uninstall, flavor):
    library, trash = interrupted_uninstall
    addon = library.root / '_forever_/Interface/AddOns/New/new.lua'
    addon.parent.mkdir(parents=True)
    addon.write_bytes(b'from an addon manager')
    if flavor:
        (library.root / '_forever_/.flavor.info').write_bytes((trash / '.flavor.info').read_bytes())
    with library.locked():
        pass
    assert addon.read_bytes() == b'from an addon manager'
    assert not trash.exists() and not library.uninstall_record.exists() and library.installed() == ['wow']


@pytest.mark.parametrize('made', ['folder', 'folder with a folder for its mark', 'file'])
def test_uninstall_names_a_folder_that_is_not_the_clients_and_goes_on_without_it(uninstall_pair, monkeypatch, made):
    import scuffle.library as module
    library, _, _ = uninstall_pair
    def crash(*args):
        raise OSError('simulated crash')
    with monkeypatch.context() as patch:
        patch.setattr(module.os, 'rename', crash)
        with library.locked(), pytest.raises(OSError, match='simulated crash'):
            library.uninstall('wowf')
    game = library.root / '_forever_'
    if made == 'file':
        game.rename(library.root.parent / 'the game')
        game.write_bytes(b'theirs')
    else:
        (game / '.flavor.info').unlink()
    if made == 'folder with a folder for its mark':
        (game / '.flavor.info').mkdir()
    with pytest.raises(UpdateError, match='_forever_ does not belong to Forever. Move that folder out'):
        with library.locked():
            pass
    assert game.read_bytes() == b'theirs' if made == 'file' else (game / 'Wow.exe').is_file()
    game.rename(library.root.parent / 'moved away')
    with library.locked():
        pass
    assert library.installed() == ['wow'] and not library.uninstall_record.exists()


def test_cleanup_keeps_content_of_a_client_that_is_still_being_installed(uninstall_pair):
    library, _, _ = uninstall_pair
    planning = library.client_dir('wowt')
    planning.mkdir(parents=True)
    (planning / 'pending.json').write_text('{"phase": "preparing"}')
    with library.locked(), pytest.raises(UpdateError, match='before cleaning up'):
        library.cleanup()


def test_uninstall_defers_cleanup_while_another_client_runs(uninstall_pair, monkeypatch):
    library, forever, _ = uninstall_pair
    monkeypatch.setattr(library, 'running', lambda code: code == 'wow')
    with library.locked():
        result = library.uninstall('wowf')
    assert 'Close' in result['cleanup']['deferred']
    assert not library.state('wowf') and library.state('wow')
    with CascStore(library.root) as store:
        assert store.has(forever.changed.ekey)
    monkeypatch.setattr(library, 'running', lambda code: False)
    with library.locked():
        library.cleanup(threshold=0.0)
    with CascStore(library.root) as store:
        assert not store.has(forever.changed.ekey)


def test_uninstall_restart_worker_finishes_journal_even_without_auto_resume(uninstall_pair, monkeypatch):
    from scuffle.downloads import DONE, FAILED, DownloadManager
    from scuffle.settings import Settings
    library, _, _ = uninstall_pair
    def crash():
        raise OSError('crash')
    with monkeypatch.context() as patch:
        patch.setattr(library, 'write_build_info', crash)
        with library.locked(), pytest.raises(OSError, match='crash'):
            library.uninstall('wowf')
    # A restored journal runs even though ordinary downloads default to paused.
    manager = DownloadManager(Settings(root=str(library.root), resume_downloads=False), Library(library.root))
    try:
        manager._worker.join(0.01)
        import time
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = manager.job('wowf')
            if job and job.status in {DONE, FAILED}:
                break
            time.sleep(0.01)
        assert job is not None and job.kind == 'uninstall' and job.status == DONE
        assert job.result['uninstalled'] == 'wowf'
        assert not library.uninstall_record.exists()
        assert not library.client_dir('wowf').exists()
    finally:
        manager.shutdown()
        manager._worker.join(5)


def test_uninstall_recovery_refuses_a_game_started_after_the_crash(uninstall_pair, monkeypatch):
    import scuffle.library as module
    library, _, _ = uninstall_pair
    def crash(*args):
        raise OSError('crash')
    with monkeypatch.context() as patch:
        patch.setattr(module.os, 'rename', crash)
        with library.locked(), pytest.raises(OSError, match='crash'):
            library.uninstall('wowf')
    restarted = Library(library.root)
    monkeypatch.setattr(module.system, 'running_executables', lambda: [
        (123, str(library.root / '_forever_/Wow.exe'), str(library.root / '_forever_'))])
    with pytest.raises(UpdateError, match='Close the client'):
        with restarted.locked():
            pass
    assert (library.root / '_forever_/Wow.exe').is_file()
    assert library.uninstall_record.exists()


def test_without_linux_mount_information_nothing_is_deleted(uninstall_pair, monkeypatch):
    import pathlib
    import scuffle.library as module
    library, _, _ = uninstall_pair
    monkeypatch.setattr(module.sys, 'platform', 'linux')
    original = pathlib.Path.read_bytes
    def read_bytes(self):
        if str(self) == '/proc/self/mountinfo':
            raise PermissionError('hidden by a sandbox')
        return original(self)
    monkeypatch.setattr(pathlib.Path, 'read_bytes', read_bytes)
    with library.locked(), pytest.raises(UpdateError, match='mount information'):
        library.uninstall('wowf')
    assert library.state('wowf') and (library.root / '_forever_').is_dir()


def test_trash_that_cannot_be_removed_never_blocks_the_library(uninstall_pair):
    library, _, _ = uninstall_pair
    trash = library.root / '.scuffle-trash-0123456789abcdef0123456789abcdef'
    locked_away = trash / 'Logs'
    locked_away.mkdir(parents=True)
    log = locked_away / 'session.log'
    log.write_text('kept by the system')
    # Linux cannot empty a folder it may not read. Windows cannot delete a file another program holds open.
    held = log.open('rb') if sys.platform == 'win32' else None
    if held is None:
        locked_away.chmod(0)
    try:
        with library.locked():
            pass                    # sweeping meets the folder and leaves it
        with library.locked():
            pass
        assert trash.exists() and library.installed() == ['wow', 'wowf']
        # Deleting it directly reports that something stayed, and does not raise.
        from scuffle.library import remove_tree
        assert remove_tree(trash) is False and (locked_away.parent).exists()
    finally:
        if held:
            held.close()
        else:
            locked_away.chmod(0o700)


def published(root):
    """The shared store's files as the game reads them: every segment and published index."""
    return {path.name: path.read_bytes() for path in sorted((root / "Data/data").iterdir()) if path.is_file()}


def wait_until(check, seconds=20):
    import time
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline
        time.sleep(0.02)


@pytest.fixture
def two_clients(tmp_path, monkeypatch):
    """Forever and Retail in one folder, and the process list, where Retail's game can run."""
    from scuffle import system
    root = tmp_path / "install"
    run_build(root, FixtureCDN(SyntheticBuild(), tmp_path / "forever"))
    retail = SyntheticBuild(product="wow", folder="_retail_", changed=b"retail")
    with updater_for(root, FixtureCDN(retail, tmp_path / "retail"), product="wow") as updater:
        updater.run()
    games = []
    game = Library(root).executable("wow")
    monkeypatch.setattr(system, "running_executables",
                        lambda *names: [(4242, str(game), str(game.parent))] if games else [])
    return root, games


@pytest.mark.parametrize("starts", ["before", "planning", "during", "last"])
def test_an_automatic_update_keeps_off_the_store_while_any_game_of_the_folder_runs(tmp_path, two_clients, starts):
    from scuffle.downloads import DONE, PAUSED, DownloadManager
    from scuffle.settings import Settings
    root, games = two_clients
    update = SyntheticBuild("0.0.1.2", changed=b"version two")
    before = {}

    class GameStartsMidway(FixtureCDN):
        def get_object(self, key, size=None):
            result = super().get_object(key, size)
            if starts == "planning" and not before:
                # While a manifest arrives, before the update stored anything.
                before.update(published(root))
                games.append("wow")
                import time
                time.sleep(1.2)
            return result

        def fetch_many(self, entries, *, as_bytes=False, **kwargs):
            for number, item in enumerate(super().fetch_many(entries, as_bytes=as_bytes, **kwargs)):
                if number == 0 and starts == "during" and not before:
                    before.update(published(root))
                    games.append("wow")         # Retail starts, not the client being updated
                    import time
                    time.sleep(1.2)             # longer than the update waits between its checks
                yield item
            if starts == "last" and not before:
                # Right after the last object, well within the time between two checks.
                before.update(published(root))
                games.append("wow")

    cdn = GameStartsMidway(update, tmp_path / "update")
    manager = DownloadManager(Settings(root=str(root), auto_update=True), Library(root),
                              client_factory=lambda code, region: cdn)
    try:
        if starts == "before":
            games.append("wow")
            before.update(published(root))
        job = manager.enqueue_automatic("wowf", "0.0.1.2")
        wait_until(lambda: job.status == PAUSED and job.held)
        # Waiting, without a window to tell it: nothing activated and no index published.
        assert installed_state(root)["version"] == "0.0.1.1"
        held = published(root)
        assert {name: data for name, data in held.items() if name.endswith(".idx")} == \
            {name: data for name, data in before.items() if name.endswith(".idx")}
        if starts in ("before", "planning"):
            assert held == before and not cdn.fetched_keys
        if starts == "during":
            # The transfer itself stops within a check: the object in flight is the last one stored.
            assert len(cdn.fetched_keys) == 1
        games.clear()
        manager.set_playing(False)              # what the window says once its scan finds no game
        wait_until(lambda: job.status == DONE)
        assert installed_state(root)["version"] == "0.0.1.2"
        # Each of the two objects the update changes, once.
        assert len(cdn.fetched_keys) == len(set(cdn.fetched_keys)) == 2
    finally:
        manager.shutdown()


@pytest.mark.parametrize("breaks", ["refused", "cut"])
def test_an_automatic_update_that_loses_its_connection_carries_on_by_itself(tmp_path, monkeypatch, breaks):
    from scuffle import downloads
    from scuffle.downloads import DONE, FAILED, QUEUED, DownloadManager
    from scuffle.settings import Settings

    monkeypatch.setattr(downloads, "RECONNECT", (0.1, 0.2), raising=False)
    root, update = tmp_path / "install", SyntheticBuild("0.0.1.2", changed=b"version two")
    run_build(root, FixtureCDN(SyntheticBuild(), tmp_path / "first"))
    offline = threading.Event()
    offline.set()
    settings = Settings(root=str(root), auto_update=True)
    with public_fixture_server(update, outage=lambda path: breaks if offline.is_set() else None) as (origin, _):
        manager = DownloadManager(settings, Library(root), client_factory=lambda code, region: CDNClient(
            tmp_path / "cache", region, code, metadata_base=origin, allow_http=True, workers=2, retries=1, timeout=2))
        seen = []
        manager.listeners.append(lambda job: seen.append(job.status))
        try:
            job = manager.enqueue_automatic("wowf", "0.0.1.2")
            wait_until(lambda: seen.count(QUEUED) >= 3 or job.status == FAILED)
            assert job.automatic and installed_state(root)["version"] == "0.0.1.1"
            offline.clear()
            wait_until(lambda: job.status == DONE)
        finally:
            manager.shutdown()
    # Never a failure, which would tell the user and hold the same version back for hours.
    assert FAILED not in seen and QUEUED in seen and not settings.auto_update_failures
    assert installed_state(root)["version"] == "0.0.1.2"


def test_a_download_the_user_started_fails_when_its_connection_is_cut_and_the_queue_carries_on(tmp_path):
    from scuffle.downloads import DONE, FAILED, DownloadManager
    from scuffle.settings import Settings

    root, offline = tmp_path / "install", threading.Event()
    offline.set()
    with public_fixture_server(SyntheticBuild(), outage=lambda path: "cut" if offline.is_set() else None) as (origin, _):
        manager = DownloadManager(Settings(root=str(root)), Library(root), client_factory=lambda code, region: CDNClient(
            tmp_path / "cache", region, code, metadata_base=origin, allow_http=True, workers=2, retries=1, timeout=2))
        try:
            manager.enqueue("wowf", "install")
            wait_until(lambda: manager.job("wowf").status == FAILED)
            assert manager.job("wowf").error and not manager.busy()
            offline.clear()
            manager.enqueue("wowf", "install")          # Try again
            wait_until(lambda: manager.job("wowf").status == DONE)
        finally:
            manager.shutdown()


def test_a_failed_automatic_update_is_told_once_and_waits_while_trying_again_by_hand_works(tmp_path, monkeypatch):
    import shutil
    from scuffle.downloads import DONE, FAILED, RUNNING, DownloadManager
    from scuffle.settings import Settings
    root = tmp_path / "install"
    run_build(root, FixtureCDN(SyntheticBuild(), tmp_path / "first"))
    real = shutil.disk_usage
    full = [True]
    monkeypatch.setattr(shutil, "disk_usage", lambda path: real(path)._replace(free=0) if full[0] else real(path))
    builds = {"0.0.1.2": SyntheticBuild("0.0.1.2", changed=b"two"), "0.0.1.3": SyntheticBuild("0.0.1.3", changed=b"three")}
    wanted = ["0.0.1.2"]
    manager = DownloadManager(Settings(root=str(root), auto_update=True), Library(root),
                              client_factory=lambda code, region: FixtureCDN(builds[wanted[0]], tmp_path / wanted[0]))
    runs = []
    manager.listeners.append(lambda job: job.status == RUNNING and (not runs or runs[-1] is not job)
                             and runs.append(job))
    try:
        job = manager.enqueue_automatic("wowf", "0.0.1.2")
        wait_until(lambda: job.status == FAILED)
        # The library's own message, which names the space needed.
        assert job.error.startswith("Not enough free space: about ") and job.error.endswith("GB are needed")
        wait_until(lambda: "wowf" in Settings.load().auto_update_failures)       # saved right after
        assert Settings.load().auto_update_failures["wowf"]["version"] == "0.0.1.2"
        # The next checks find the same version and leave it: one failure, no loop.
        assert manager.enqueue_automatic("wowf", "0.0.1.2") is None
        assert manager.job("wowf") is job and len(runs) == 1
        # Three hours later, or with a newer version, it is tried again by itself.
        manager.settings.auto_update_failures["wowf"]["at"] -= 3 * 3600
        wanted[0] = "0.0.1.3"
        again = manager.enqueue_automatic("wowf", "0.0.1.3")
        wait_until(lambda: again.status == FAILED)
        assert len(runs) == 2 and manager.enqueue_automatic("wowf", "0.0.1.3") is None
        # Try again works at once.
        full[0] = False
        manual = manager.enqueue("wowf", "update")
        wait_until(lambda: manual.status == DONE)
        assert installed_state(root)["version"] == "0.0.1.3" and not manual.automatic
    finally:
        manager.shutdown()


def test_cleanup_refuses_when_an_installed_client_is_missing_its_plan(tmp_path):
    from scuffle.library import LibraryError
    root = tmp_path / "library"
    library = Library(root)
    library.create()
    client = library.client_dir("wow")
    client.mkdir(parents=True)
    (client / "state.json").write_text(json.dumps(client_record("wow", "_retail_")))
    with library.locked():
        with pytest.raises(LibraryError, match="missing its install plan"):
            library.cleanup()


def republish(build, part):
    """Blizzard publishes a new CDN configuration or keyring for the same build."""
    data = b"archives =\n# republished\n" if part == "cdn" else b"keyring two\n"
    key = md5(data).hex()
    build.configs[key] = data
    build.version["CDNConfig" if part == "cdn" else "KeyRing"] = key
    return key


def game_files(root):
    return {path: path.read_bytes() for path in (root / "_forever_").rglob("*") if path.is_file()}


@pytest.mark.parametrize("part", ["cdn", "keyring"])
def test_a_new_cdn_configuration_or_keyring_of_the_installed_build_is_recorded_without_an_update(tmp_path, part):
    from scuffle.library import refresh_published, update_available
    root, build = tmp_path / "install", SyntheticBuild(version_keyring=b"keyring one\n")
    run_build(root, FixtureCDN(build, tmp_path / "first"))
    files = game_files(root)
    key = republish(build, part)
    client, library = FixtureCDN(build, tmp_path / "second"), Library(root)
    assert update_available(library, "wowf", client) is False
    with library.locked():
        assert refresh_published(library, "wowf", client) is True
        assert refresh_published(library, "wowf", client) is False
    assert library.state("wowf")["cdn_config" if part == "cdn" else "keyring"] == key
    assert key in (root / ".build.info").read_text()
    assert client.metadata_keys == client.fetched_keys == []
    assert game_files(root) == files
    # The check compares the state, .build.info and every configuration it names.
    with updater_for(root, FixtureCDN(build, tmp_path / "verify")) as updater:
        assert updater.verify()["ok"]


def test_a_new_build_is_an_update_and_its_configuration_is_left_to_that_update(tmp_path):
    from scuffle.library import refresh_published, update_available
    root = tmp_path / "install"
    run_build(root, FixtureCDN(SyntheticBuild(), tmp_path / "first"))
    library = Library(root)
    before = library.state("wowf")
    client = FixtureCDN(SyntheticBuild("0.0.1.2", changed=b"version two"), tmp_path / "second")
    assert update_available(library, "wowf", client) is True
    with library.locked():
        assert refresh_published(library, "wowf", client) is False
    assert library.state("wowf") == before


def test_an_update_to_a_new_cdn_configuration_of_the_same_build_keeps_its_plan(tmp_path):
    root, build = tmp_path / "install", SyntheticBuild()
    run_build(root, FixtureCDN(build, tmp_path / "first"))
    republish(build, "cdn")
    stages = []
    result = run_build(root, FixtureCDN(build, tmp_path / "second"), progress=lambda event: stages.append(event["stage"]))
    assert result["complete"] and "planning" not in stages


def test_a_pause_stops_planning_and_the_installed_build_stays_whole_and_playable(tmp_path):
    from scuffle.library import Cancelled
    root = tmp_path / "install"
    run_build(root, FixtureCDN(SyntheticBuild(), tmp_path / "first"))
    planning = []
    client = FixtureCDN(SyntheticBuild("0.0.1.2", changed=b"version two"), tmp_path / "second")
    with updater_for(root, client, progress=lambda event: planning.append(event["stage"] == "planning"),
                     cancelled=lambda: any(planning)) as updater:
        with pytest.raises(Cancelled):
            updater.run()
    assert client.fetched_keys == []
    plan = sqlite3.connect(root / ".scuffle/clients/wowf/plan.sqlite")
    try:
        # Half a plan describes no build, so the check plans the installed one for itself.
        assert plan.execute("SELECT count(*) FROM metadata WHERE name='signature'").fetchone() == (0,)
    finally:
        plan.close()
    with updater_for(root, FixtureCDN(SyntheticBuild(), tmp_path / "verify")) as updater:
        assert updater.verify()["ok"]
    library = Library(root)
    assert library.state("wowf")["version"] == "0.0.1.1" and library.playable("wowf")


@pytest.mark.parametrize("phase, playable", [("preparing", True), ("downloading", True), ("activating", False)])
def test_an_unfinished_update_leaves_the_installed_build_playable_until_it_replaces_it(tmp_path, phase, playable):
    from scuffle.library import atomic_json
    root = tmp_path / "install"
    run_build(root, FixtureCDN(SyntheticBuild(), tmp_path / "first"))
    library = Library(root)
    atomic_json(library.client_dir("wowf") / "pending.json", {"phase": phase})
    assert library.playable("wowf") is playable


@pytest.mark.parametrize("record", [
    '{"phase": "activating"}', "{}", '{"phase": null}', '{"phase": "act"}', '{"phase": "preparing", "replacing": "yes"}', '{"ph'])
def test_a_retry_of_an_activation_that_was_or_may_have_been_interrupted_is_never_playable(tmp_path, record):
    from scuffle.library import Cancelled
    root = tmp_path / "install"
    run_build(root, FixtureCDN(SyntheticBuild(), tmp_path / "first"))
    library = Library(root)
    # A crash while files were replaced, then a retry that pauses before it activates again.
    (library.client_dir("wowf") / "pending.json").write_text(record)
    assert not library.playable("wowf")
    planning = []
    with pytest.raises(Cancelled):
        run_build(root, FixtureCDN(SyntheticBuild("0.0.1.2", changed=b"version two"), tmp_path / "second"),
                  progress=lambda event: planning.append(event["stage"] == "planning"),
                  cancelled=lambda: any(planning))
    assert library.pending("wowf")["phase"] == "preparing" and not library.playable("wowf")


def test_the_activating_phase_is_durable_before_the_indexes_are_published(tmp_path, monkeypatch):
    root = tmp_path / "install"
    run_build(root, FixtureCDN(SyntheticBuild(), tmp_path / "first"))
    phases = []
    publish = CascStore.publish

    def recorded(store, *args, **kwargs):
        phases.append(Library(root).pending("wowf")["phase"])
        return publish(store, *args, **kwargs)
    monkeypatch.setattr(CascStore, "publish", recorded)
    run_build(root, FixtureCDN(SyntheticBuild("0.0.1.2", changed=b"version two"), tmp_path / "second"))
    assert phases == ["activating"]


def test_cleanup_refuses_the_empty_plan_a_check_leaves_for_a_client_without_one(tmp_path):
    root, build = tmp_path / "install", SyntheticBuild()
    run_build(root, FixtureCDN(build, tmp_path / "first"))
    (root / ".scuffle/clients/wowf/plan.sqlite").unlink()
    with updater_for(root, FixtureCDN(build, tmp_path / "verify")) as updater:
        assert updater.verify()["ok"]
    assert (root / ".scuffle/clients/wowf/plan.sqlite").is_file()
    with install_lock(root) as library, pytest.raises(UpdateError, match="missing its install plan"):
        library.cleanup()
    with CascSource(root) as published:
        assert published.read(build.common.ekey) == build.common.encoded


def test_a_plan_is_signed_only_once_it_lists_every_object_it_needs(tmp_path, monkeypatch):
    from scuffle.library import Plan
    root = tmp_path / "install"
    run_build(root, FixtureCDN(SyntheticBuild(), tmp_path / "first"))
    add = Plan.add

    def failing(plan, entries):
        entries = list(entries)
        if entries and all(entry.priority == -10 for entry in entries):
            raise OSError("the disk is full")
        return add(plan, entries)
    monkeypatch.setattr(Plan, "add", failing)
    with pytest.raises(OSError):
        run_build(root, FixtureCDN(SyntheticBuild("0.0.1.2", changed=b"version two"), tmp_path / "second"))
    plan = sqlite3.connect(root / ".scuffle/clients/wowf/plan.sqlite")
    try:
        assert plan.execute("SELECT count(*) FROM metadata WHERE name='signature'").fetchone() == (0,)
    finally:
        plan.close()


def test_a_complete_plan_signed_by_an_earlier_version_is_kept_for_the_same_build(tmp_path):
    root, build = tmp_path / "install", SyntheticBuild()
    run_build(root, FixtureCDN(build, tmp_path / "first"))
    # Earlier versions signed a plan with the whole snapshot, CDN configuration included.
    plan = sqlite3.connect(root / ".scuffle/clients/wowf/plan.sqlite")
    try:
        state = installed_state(root)
        legacy = {name: state[name] for name in ("product", "region", "locale", "version", "build_config",
                                                 "cdn_config", "version_record", "cdn_record", "folder", "keyring")}
        plan.execute("UPDATE metadata SET value=? WHERE name='signature'", (json.dumps(legacy, sort_keys=True),))
        plan.commit()
    finally:
        plan.close()
    republish(build, "cdn")
    stages = []
    run_build(root, FixtureCDN(build, tmp_path / "second"), progress=lambda event: stages.append(event["stage"]))
    assert "planning" not in stages


def test_a_new_cdn_hosts_row_of_the_installed_build_is_recorded(tmp_path):
    from scuffle.library import refresh_published
    root, build = tmp_path / "install", SyntheticBuild()
    run_build(root, FixtureCDN(build, tmp_path / "first"))
    build.cdn["Hosts"] = "moved.invalid"
    library = Library(root)
    with library.locked():
        assert refresh_published(library, "wowf", FixtureCDN(build, tmp_path / "second")) is True
    assert "moved.invalid" in (root / ".build.info").read_text()
    with updater_for(root, FixtureCDN(build, tmp_path / "verify")) as updater:
        assert updater.verify()["ok"]


def test_a_refresh_interrupted_after_build_info_is_settled_at_the_next_start_without_the_network(tmp_path,
                                                                                                 monkeypatch):
    from scuffle.downloads import DownloadManager
    from scuffle.settings import Settings
    root, build = tmp_path / "install", SyntheticBuild()
    run_build(root, FixtureCDN(build, tmp_path / "first"))
    library = Library(root)
    # A crash after .build.info named a new CDN configuration, before the state did.
    library.write_build_info(replacing=library.state("wowf") | {"version_record": build.version | {
        "CDNConfig": "f" * 32}})
    monkeypatch.setattr(DownloadManager, "_run", lambda self: None)
    manager = DownloadManager(Settings(root=str(root)), Library(root))
    try:
        with updater_for(root, FixtureCDN(build, tmp_path / "verify")) as updater:
            assert updater.verify()["ok"]
    finally:
        manager.shutdown()


# Cut short, no JSON at all, JSON of another shape, and records that lack something or hold another type.
DAMAGED_STATES = {
    'empty': b'', 'cut': b'{"product": "wow", "vers', 'bytes': b'\xff\xfe', 'list': b'[1]', 'null': b'null',
    'nested': b'[' * 200_000, 'product_only': b'{"product": "wow"}',
    'no_build': json.dumps({k: v for k, v in client_record('wow', '_retail_').items() if k != 'build_config'}).encode(),
    'no_hosts': json.dumps(client_record('wow', '_retail_') | {'cdn_record': {'Path': 'tpr/wow'}}).encode(),
    'files': json.dumps(client_record('wow', '_retail_') | {'managed_files': [1]}).encode(),
    'size': json.dumps(client_record('wow', '_retail_') | {'encoded_bytes': '5'}).encode(),
    'another_product': json.dumps(client_record('wowf', '_retail_')).encode(),
    'another_client': json.dumps(client_record()).encode(),
    'no_text': json.dumps(client_record('wow', '_retail_') | {'cdn_record': {'Path': 'a', 'Hosts': '\ud800'}}).encode(),
    'two_columns': json.dumps(client_record('wow', '_retail_') | {'keyring': 'ab|cd'}).encode(),
    'no_date': json.dumps(client_record('wow', '_retail_') | {'updated_at_unix': 10 ** 30}).encode()}


def files_of(root):
    """Every file but the lock, which is only opened."""
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob('*')
            if path.is_file() and path.name != 'library.lock'}


def info_rows(library):
    return {row['Product']: row for row in parse_psv((library.root / '.build.info').read_bytes())}


@pytest.mark.parametrize('damage', DAMAGED_STATES)
def test_an_update_goes_on_beside_a_client_with_a_damaged_record(uninstall_pair, tmp_path, damage):
    library, _, retail = uninstall_pair
    state = library.client_dir('wow') / 'state.json'
    state.write_bytes(DAMAGED_STATES[damage])
    row = info_rows(library)['wow']
    result = run_build(library.root, FixtureCDN(SyntheticBuild('0.0.1.2', changed=b'version two'), tmp_path / 'update'))
    assert result['version'] == '0.0.1.2' and library.state('wowf')['version'] == '0.0.1.2'
    assert library.playable('wowf') and library.pending('wowf') is None
    assert library.installed() == ['wowf'] and library.damaged() == ['wow']
    assert 'World of Warcraft' in library.damage('wow') and str(state) in library.damage('wow')
    # The damaged client keeps its row and its content, and its record stays for the user to look at.
    assert info_rows(library)['wow'] == row and info_rows(library)['wowf']['Version'] == '0.0.1.2'
    assert state.read_bytes() == DAMAGED_STATES[damage]
    with library.locked(), pytest.raises(UpdateError, match='record of World of Warcraft is damaged'):
        library.cleanup(threshold=0.0)
    with CascStore(library.root) as store:
        assert store.has(retail.changed.ekey)
    with updater_for(library.root, FixtureCDN(retail, tmp_path / 'verify')) as updater:
        assert updater.verify()['ok']


@pytest.mark.skipif(sys.platform == 'win32' or os.geteuid() == 0, reason='Needs files this user cannot read')
def test_a_table_that_cannot_be_read_stops_an_update_before_it_replaces_a_file(uninstall_pair, tmp_path):
    library, _, _ = uninstall_pair
    (library.client_dir('wow') / 'state.json').write_text('{}')
    table, game = library.root / '.build.info', files_of(library.root / '_forever_')
    update = FixtureCDN(SyntheticBuild('0.0.1.2', changed=b'version two'), tmp_path / 'update')
    table.chmod(0)
    try:
        with pytest.raises(PermissionError, match='build.info'):
            run_build(library.root, update)
    finally:
        table.chmod(0o600)
    assert library.playable('wowf') and files_of(library.root / '_forever_') == game
    run_build(library.root, update)
    assert library.state('wowf')['version'] == '0.0.1.2' and list(info_rows(library)) == ['wow', 'wowf']


@pytest.mark.parametrize('row, column', [('cdn', 'Hosts'), ('cdn', 'Path'), ('version', 'VersionsName')])
def test_a_record_of_what_blizzard_published_with_an_empty_column_is_no_damaged_one(tmp_path, row, column):
    from scuffle.library import refresh_published
    root, build = tmp_path / 'install', SyntheticBuild()
    library = Library(root)
    run_build(root, FixtureCDN(build, tmp_path / 'first'))
    getattr(build, row)[column] = ''
    if row == 'cdn':        # a new version text alone is not recorded
        with library.locked():
            assert refresh_published(library, 'wowf', FixtureCDN(build, tmp_path / 'refresh'))
        assert library.state('wowf')['cdn_record'][column] == '' and library.playable('wowf')
    run_build(root, FixtureCDN(build, tmp_path / 'again'))
    assert library.state('wowf')[f'{row}_record'][column] == ''
    assert library.playable('wowf') and not library.damaged()


def test_a_client_with_a_damaged_record_is_installed_again_over_its_files(uninstall_pair, tmp_path):
    library, _, retail = uninstall_pair
    game = library.root / '_retail_'
    (game / 'WTF/Config.wtf').write_bytes(b'the choices of the user')
    (game / 'INTERFACE/AddOns').mkdir(parents=True)
    (game / 'INTERFACE/AddOns/mine.lua').write_bytes(b'addon')
    before, state = files_of(game), library.state('wow')
    (library.client_dir('wow') / 'state.json').write_text('{"product": "wow"}')
    assert library.last_place('wow') == {'region': 'eu', 'locale': 'enUS'}
    cdn = FixtureCDN(retail, tmp_path / 'again')
    run_build(library.root, cdn, product='wow')
    assert not cdn.fetched_keys and files_of(game) == before
    assert not library.damaged() and library.installed() == ['wow', 'wowf'] and library.playable('wow')
    assert library.state('wow') | {'updated_at_unix': 0} == state | {'updated_at_unix': 0}
    with library.locked():
        library.cleanup()


def test_a_client_with_a_damaged_record_is_not_written_while_its_game_runs(uninstall_pair, tmp_path, monkeypatch):
    library, _, _ = uninstall_pair
    (library.client_dir('wow') / 'state.json').write_text('{}')
    game = library.root / '_retail_'
    monkeypatch.setattr('scuffle.system.running_executables', lambda *names: [(7, str(game / 'Wow.exe'), str(game))])
    before = files_of(game)
    newer = SyntheticBuild('0.0.2.3', changed=b'retail three', product='wow', folder='_retail_')
    with pytest.raises(UpdateError, match='Close World of Warcraft'):
        run_build(library.root, FixtureCDN(newer, tmp_path / 'newer'), product='wow')
    assert files_of(game) == before


@pytest.mark.parametrize('mark', ['kept', 'damaged', 'gone', 'another'])
def test_the_running_game_of_a_client_with_a_damaged_record_is_found_by_the_mark_of_its_folder(
        uninstall_pair, monkeypatch, mark):
    library, _, _ = uninstall_pair
    game = library.root / '_retail_'
    running = [(7, str(game / 'Wow.exe'), str(game))]
    monkeypatch.setattr('scuffle.system.running_executables', lambda *names: running)
    monkeypatch.setattr('scuffle.system.game_processes', lambda path: [7] if path == game / 'Wow.exe' else [])
    (library.client_dir('wow') / 'state.json').write_text('{}')
    (library.root / 'notes.txt').write_text('of the user')
    if mark == 'gone':
        (game / '.flavor.info').unlink()
    elif mark != 'kept':
        (game / '.flavor.info').write_bytes(b'\xff\0' if mark == 'damaged' else b'Product Flavor!STRING:0\nwowt\n')
    if mark == 'another':
        assert library.running_games() == [] and library.game_processes('wow') == (None, [])
        return
    assert library.running_games() == ['wow'] and library.game_processes('wow') == (game / 'Wow.exe', [7])
    # The folder of a client with a whole record is never taken for the damaged one's.
    game = library.root / '_forever_'
    running[:] = [(7, str(game / 'Wow.exe'), str(game))]
    (game / '.flavor.info').unlink()
    assert library.running_games() == ['wowf']
    running.clear()
    assert library.running_games() == []


@pytest.mark.skipif(sys.platform == 'win32' or not hasattr(os, 'geteuid') or os.geteuid() == 0,
                    reason='needs a folder this user may not list')
def test_a_folder_the_user_may_not_list_does_not_hide_which_games_run(uninstall_pair, monkeypatch):
    library, _, _ = uninstall_pair
    game = library.root / '_retail_'
    monkeypatch.setattr('scuffle.system.running_executables', lambda *names: [(7, str(game / 'Wow.exe'), str(game))])
    (library.client_dir('wow') / 'state.json').write_text('{}')
    lost = library.root / 'lost+found'
    lost.mkdir(mode=0)
    try:
        assert library.running_games() == ['wow']
    finally:
        lost.chmod(0o700)


def test_no_product_is_installed_over_the_folder_of_a_client_with_a_damaged_record(uninstall_pair, tmp_path):
    library, _, _ = uninstall_pair
    (library.client_dir('wow') / 'state.json').write_text('{}')
    before = files_of(library.root / '_retail_')
    event = SyntheticBuild('0.0.3.3', changed=b'event content', product='wowe1', folder='_retail_')
    with pytest.raises(UpdateError, match='_retail_, which World of Warcraft already uses'):
        run_build(library.root, FixtureCDN(event, tmp_path / 'event-cache'), product='wowe1')
    assert files_of(library.root / '_retail_') == before


@pytest.mark.parametrize('text', ['', '{"folder": 5}', '{"phase": "downl'])
def test_a_damaged_record_of_an_update_is_no_playable_client_and_the_next_update_settles_it(
        uninstall_pair, tmp_path, text):
    library, _, retail = uninstall_pair
    pending = library.client_dir('wow') / 'pending.json'
    pending.write_text(text)
    assert not library.playable('wow') and library.playable('wowf')
    run_build(library.root, FixtureCDN(SyntheticBuild('0.0.1.2', changed=b'version two'), tmp_path / 'update'))
    assert library.playable('wowf') and pending.read_text() == text
    run_build(library.root, FixtureCDN(retail, tmp_path / 'again'), product='wow')
    assert library.playable('wow') and not pending.exists()


def test_uninstall_goes_on_beside_a_client_with_a_damaged_record(interrupted_uninstall):
    library, trash = interrupted_uninstall
    state = library.client_dir('wow') / 'state.json'
    state.write_text('[1]')
    retail = files_of(library.root / '_retail_')
    with library.locked():
        assert 'record of World of Warcraft is damaged' in library.recovered_uninstall['cleanup']['deferred']
    assert not library.uninstall_record.exists() and not trash.exists()
    assert list(info_rows(library)) == ['wow'] and files_of(library.root / '_retail_') == retail


def test_uninstall_removes_a_client_beside_one_with_a_damaged_record(uninstall_pair):
    library, _, retail = uninstall_pair
    (library.client_dir('wow') / 'state.json').write_text('{"folder": 5}')
    before = files_of(library.root / '_retail_')
    with library.locked():
        library.uninstall('wowf')
        with pytest.raises(UpdateError, match='record of World of Warcraft is damaged'):
            library.uninstall('wow')
    assert not (library.root / '_forever_').exists() and files_of(library.root / '_retail_') == before
    with CascStore(library.root) as store:
        assert store.has(retail.changed.ekey)


DAMAGED_UNINSTALLS = ['', '{}', '[]', '{"code": "wowf"', '{"code": "wowf"}',
                      json.dumps({'code': 'wowf', 'folder': '_forever_', 'token': '../..', 'keep_settings': True}),
                      json.dumps({'code': 'wowf', 'folder': '_forever_', 'token': 'ab' * 16})]


@pytest.mark.parametrize('text', DAMAGED_UNINSTALLS)
def test_uninstall_with_a_damaged_record_changes_nothing_until_the_user_settled_it(interrupted_uninstall, tmp_path, text):
    library, trash = interrupted_uninstall
    settings = (trash / 'WTF/Config.wtf').read_bytes()
    library.uninstall_record.write_text(text)
    before = files_of(library.root)
    # Which client it was would be a guess, so all of them show and none can be changed.
    assert library.installed() == ['wow', 'wowf'] and library.state('wow') and library.removing() is None
    assert str(library.uninstall_record) in library.uninstall_damage()
    for change in (library.locked().__enter__, library.uninstalling):
        with pytest.raises(UpdateError, match='unfinished uninstall is damaged'):
            change()
    assert files_of(library.root) == before
    # As the message says: the trash to a safe place, then the record.
    trash.rename(tmp_path / 'safe')
    library.uninstall_record.unlink()
    with library.locked():
        library.uninstall('wowf')
    assert library.installed() == ['wow'] and not library.client_dir('wowf').exists()
    assert (tmp_path / 'safe/WTF/Config.wtf').read_bytes() == settings


@pytest.mark.skipif(sys.platform == 'win32' or os.geteuid() == 0, reason='Needs files this user cannot read')
def test_a_record_that_cannot_be_read_is_no_damaged_one(uninstall_pair):
    library, _, _ = uninstall_pair
    for path, look in [(library.client_dir('wow') / 'state.json', library.damaged),
                       (library.client_dir('wow') / 'state.json', library.installed),
                       (library.client_dir('wow') / 'pending.json', lambda: library.pending('wow')),
                       (library.uninstall_record, library.uninstall_damage)]:
        kept = path.read_bytes() if path.exists() else None
        path.write_bytes(kept or b'{}')
        path.chmod(0)
        try:
            with pytest.raises(PermissionError):
                look()
        finally:
            path.chmod(0o600)
            path.write_bytes(kept) if kept else path.unlink()


def test_the_command_line_lists_a_damaged_client_and_says_what_helps(uninstall_pair, tmp_path, capsys):
    from scuffle import cli
    library, _, _ = uninstall_pair
    state = library.client_dir('wow') / 'state.json'
    state.write_text('{"product": "wow"}')
    cli.main(['--root', str(library.root), 'clients'])
    rows = {row['client']: row for row in json.loads(capsys.readouterr().out)}
    assert (rows['wow']['damaged'], rows['wow']['installed']) == (True, None)
    assert (rows['wowf']['damaged'], rows['wowf']['installed']) == (False, '0.0.1.1')
    with pytest.raises(UpdateError, match='record of World of Warcraft is damaged.*state.json'):
        cli.main(['--root', str(library.root), 'verify', 'wow'])
