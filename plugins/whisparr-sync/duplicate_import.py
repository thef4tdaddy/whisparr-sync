"""Local duplicate evidence and guarded cleanup inside the Stash container."""

import hashlib
import json
import os
import stat
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class DuplicateReview(ValueError):
    pass


def identity(info):
    if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
        raise DuplicateReview("Expected a nonempty regular media file")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def write_case(path, case):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(case, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temporary, path)
            directory = os.open(path.parent, DIR_FLAGS)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)


def local_library_path(config, remote_path):
    source = Path(remote_path)
    if not source.is_absolute() or ".." in source.parts:
        raise DuplicateReview("Whisparr did not provide a safe absolute library path")
    matches = [(len(Path(remote).parts), Path(local) / source.relative_to(remote))
               for remote, local in config.PATH_MAPPING.items() if source.is_relative_to(remote)]
    if not matches:
        return source
    most_specific = max(length for length, _ in matches)
    choices = {path for length, path in matches if length == most_specific}
    if len(choices) != 1:
        raise DuplicateReview("Whisparr library path mapping is ambiguous")
    return choices.pop()


@contextmanager
def directory_at(root, path):
    if not root.is_absolute() or root.resolve() != root:
        raise DuplicateReview("Duplicate roots must be real absolute directories")
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        raise DuplicateReview("Media path is outside its configured duplicate root") from None
    if not parts or any(part.startswith(".") for part in parts):
        raise DuplicateReview("Hidden paths and parent traversal are excluded")
    directory = os.open(root, DIR_FLAGS)
    try:
        for part in parts[:-1]:
            child = os.open(part, DIR_FLAGS, dir_fd=directory)
            os.close(directory)
            directory = child
        yield directory, parts[-1]
    finally:
        os.close(directory)


def read_file(root, path):
    with directory_at(root, path) as (directory, name):
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        return identity(info), info.st_nlink


class DuplicateImports:
    def __init__(self, config):
        self.config = config
        self.root = config.DUPLICATE_INCOMING_ROOT
        self.library = config.DUPLICATE_LIBRARY_ROOT
        self.directory = config.STATE_DIRECTORY / "duplicate-imports"
        if bool(self.root) != bool(self.library) or (config.DUPLICATE_DELETE_ENABLED and not self.root):
            raise DuplicateReview("Both duplicate roots are required")
        if self.root and self.library and (
            self.root.is_relative_to(self.library) or self.library.is_relative_to(self.root)
        ):
            raise DuplicateReview("Incoming and library duplicate roots must be disjoint")

    def inspect(self, sync, registered):
        incoming = sync.stash_scene.paths[0]
        if not self.root or not self.library or not incoming.is_relative_to(self.root):
            return None
        if not registered.get("path"):
            raise DuplicateReview("Whisparr has a registered file without a usable path")
        existing = local_library_path(self.config, registered["path"])
        try:
            incoming_id, links = read_file(self.root, incoming)
            existing_id, _ = read_file(self.library, existing)
        except OSError:
            raise DuplicateReview("Could not verify both local files; incoming file kept for review") from None
        if incoming_id[:2] == existing_id[:2]:
            raise DuplicateReview("Incoming and registered paths share a file; incoming path retained")
        if registered.get("size") not in (None, 0, existing_id[2]):
            raise DuplicateReview("Registered file size differs from the local library file")
        return self.record(sync, registered, incoming, incoming_id, links, existing, existing_id)

    def record(self, sync, registered, incoming, incoming_id, links, existing, existing_id):
        if not sync.stash_scene.id:
            raise DuplicateReview("Stash did not provide a usable scene ID")
        scene_id = str(sync.stash_scene.id)
        instance = self.config.SMUTWORKS_STASH_INSTANCE.strip() or "solo"
        key_parts = [instance, scene_id, sync.stash_scene.stashdb_id, str(incoming), incoming_id,
                     str(existing), existing_id, sync.whisparr_scene.id, registered["id"]]
        key = hashlib.sha256(json.dumps(key_parts).encode()).hexdigest()
        path = self.directory / (key + ".json")
        if path.exists():
            return json.loads(path.read_text())
        quality = registered.get("quality")
        if isinstance(quality, dict):
            quality = quality.get("quality")
        quality = quality.get("name") if isinstance(quality, dict) else None
        case = {
            "id": key, "scene_id": scene_id, "instance": instance,
            "stashdb_id": sync.stash_scene.stashdb_id, "movie_id": sync.whisparr_scene.id,
            "movie_file_id": registered["id"], "incoming": str(incoming), "existing": str(existing),
            "incoming_id": incoming_id, "existing_id": existing_id,
            "quality": quality[:200] if isinstance(quality, str) and quality else None,
            "incoming_quality": (f"{sync.stash_scene.files[0].height}p"
                                 if sync.stash_scene.files[0].height else None),
            "cleanup_allowed": self.config.DUPLICATE_DELETE_ENABLED and links == 1,
            "occurred_at": datetime.now(timezone.utc).isoformat(), "created_ns": time.time_ns(),
            "state": "review",
        }
        write_case(path, case)
        return case

    def delete(self, case, verify):
        if case["state"] == "deleted":
            return
        if not self.config.DUPLICATE_DELETE_ENABLED or not case["cleanup_allowed"]:
            raise DuplicateReview("Local duplicate cleanup is disabled for this file")
        if not self.root or not self.library:
            raise DuplicateReview("Duplicate roots are not configured")
        existing_id, _ = read_file(self.library, Path(case["existing"]))
        if existing_id != case["existing_id"]:
            raise DuplicateReview("Registered library file changed; incoming file retained")
        incoming = Path(case["incoming"])
        root_fd = os.open(self.root, DIR_FLAGS)
        try:
            try:
                os.mkdir(".smutworks-duplicate-cleanup", mode=0o700, dir_fd=root_fd)
            except FileExistsError:
                pass
            stage = os.open(".smutworks-duplicate-cleanup", DIR_FLAGS, dir_fd=root_fd)
            try:
                stage_stat = os.fstat(stage)
                if stage_stat.st_uid != os.geteuid() or stage_stat.st_mode & 0o077:
                    raise DuplicateReview("Cleanup staging directory is not private")
                self.delete_staged(case, incoming, stage, verify)
            finally:
                os.close(stage)
        finally:
            os.close(root_fd)

    def delete_staged(self, case, incoming, stage, verify):
        key = case["id"]
        state_file = self.directory / (key + ".json")
        with directory_at(self.root, incoming) as (source, name):
            try:
                staged = os.stat(key, dir_fd=stage, follow_symlinks=False)
            except FileNotFoundError:
                if case["state"] == "unlinking":
                    try:
                        os.stat(name, dir_fd=source, follow_symlinks=False)
                    except FileNotFoundError:
                        case["state"] = "deleted"
                        write_case(state_file, case)
                        return
                    raise DuplicateReview("An incoming file is present after interrupted cleanup")
                verify(case)
                original = os.stat(name, dir_fd=source, follow_symlinks=False)
                if identity(original) != case["incoming_id"] or original.st_nlink != 1:
                    raise DuplicateReview("Incoming file changed or is shared; kept for review")
                os.rename(name, key, src_dir_fd=source, dst_dir_fd=stage)
                os.fsync(source)
                os.fsync(stage)
                staged = os.stat(key, dir_fd=stage, follow_symlinks=False)
            try:
                if identity(staged) != case["incoming_id"] or staged.st_nlink != 1:
                    raise DuplicateReview("Staged file changed or is shared; cleanup blocked")
                verify(case)
                if read_file(self.library, Path(case["existing"]))[0] != case["existing_id"]:
                    raise DuplicateReview("Registered library file changed during cleanup")
            except (DuplicateReview, OSError):
                try:
                    os.link(key, name, src_dir_fd=stage, dst_dir_fd=source, follow_symlinks=False)
                except OSError:
                    raise DuplicateReview("Cleanup stopped; the staged copy was retained") from None
                os.unlink(key, dir_fd=stage)
                os.fsync(stage)
                os.fsync(source)
                raise
            case["state"] = "unlinking"
            write_case(state_file, case)
            os.unlink(key, dir_fd=stage)
            os.fsync(stage)
            case["state"] = "deleted"
            write_case(state_file, case)
