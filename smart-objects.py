#!/usr/bin/env python3
#
# Smart Objects: Photoshop's Smart Object workflow for GIMP 3.2, built on
# GIMP's link layers (a layer rendered from a file, re-rendered whenever
# that file changes, whose moves/scales/rotations stay non-destructive).
#
#   Layer > Smart Object > Convert to Linked Smart Object
#   Layer > Smart Object > Convert to Smart Object (Embedded)
#   Layer > Smart Object > Embed Linked Data
#   Layer > Smart Object > Unembed (Convert to Linked)
#   Layer > Smart Object > Edit Contents
#   Layer > Smart Object > Replace Contents...
#   Layer > Smart Object > Relink to File...
#   Layer > Smart Object > Make Unique
#   Layer > Smart Object > Export Contents...
#   Layer > Smart Object > New Smart Object via Copy
#   Layer > Smart Object > Convert to Layers (Unpack)
#   Layer > Smart Object > Save & Sync Smart Objects
#   Layer > Smart Object > Smart Object Info
#   Layer > Smart Object > Cleanup Unused Files
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 3 of the License, or
# (at your option) any later version.

import os
import re
import sys
import io
import zlib
import base64
import binascii
import hashlib
import shutil
import tempfile
import time
import json

import gi

gi.require_version("Gimp", "3.0")
from gi.repository import Gimp
from gi.repository import GLib, GObject, Gio

import gettext

DOMAIN = "smart-objects"
LOCALE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "locale")
_ = gettext.translation(DOMAIN, LOCALE_DIR, fallback=True).gettext

CONVERT_PROC = "smart-object-convert"
CONVERT_EMBEDDED_PROC = "smart-object-convert-embedded"
EMBED_PROC = "smart-object-embed"
UNEMBED_PROC = "smart-object-unembed"
EDIT_PROC = "smart-object-edit"
REPLACE_PROC = "smart-object-replace"
RELINK_PROC = "smart-object-relink"
MAKE_UNIQUE_PROC = "smart-object-make-unique"
EXPORT_PROC = "smart-object-export"
DUPLICATE_PROC = "smart-object-duplicate-independent"
UNPACK_PROC = "smart-object-unpack"
INFO_PROC = "smart-object-info"
CLEANUP_PROC = "smart-object-cleanup"
RESTORE_PROC = "smart-object-restore"
SYNC_PROC = "smart-object-save-sync"
WATCHER_PROC = "smart-object-watcher"

MENU = "<Image>/Layer/Smart Object"
LAYERS_MENU = "<Layers>/Layers Menu/Smart Object"

PARASITE_SOURCE = "gimp-smart-obj-src"
PARASITE_META = "gimp-smart-obj-meta"

try:
    _PERSISTENT = Gimp.ParasiteFlags.PERSISTENT
except AttributeError:
    _PERSISTENT = 1


def _log_error(context, exc):
    print(f"[smart-objects] {context}: {exc}", file=sys.stderr)


def _gfile_path(gfile):
    get_path = getattr(gfile, "get_path", None)
    if callable(get_path):
        try:
            return get_path()
        except Exception:
            pass
    return gfile if isinstance(gfile, str) else str(gfile)


def _set_link_file(link, gfile):
    """Set the link layer's file.

    Returns the binding's result. A falsy-but-not-None result is treated as
    failure (raises RuntimeError); None is treated as success because the
    binding may not return a value. Exceptions from set_file propagate
    unchanged.
    """
    result = link.set_file(gfile)
    if result is not None and not result:
        raise RuntimeError(_("GIMP could not load %s") % _gfile_path(gfile))
    return result


def error(procedure, message):
    return procedure.new_return_values(Gimp.PDBStatusType.EXECUTION_ERROR, GLib.Error(message))


def success(procedure):
    return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS, GLib.Error())


def safe_name(name):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name).strip(" .")
    return (name or "Smart Object")[:80]


def _portable_basename(path):
    """Extract basename across both POSIX ('/') and Windows ('\\') paths."""
    if not path:
        return ""
    parts = [p for p in re.split(r"[\\/]+", path) if p]
    return parts[-1] if parts else ""


def _is_unsaved_image(image):
    f = image.get_xcf_file() or image.get_file()
    return f is None or not f.get_path()


def contents_dir(image):
    """Folder for the smart object files of image.
    Uses '<image name> smart objects/' next to saved XCF, or falls back to
    '<Gimp.directory()>/gimp-smart-objects/' for unsaved images."""
    f = image.get_xcf_file() or image.get_file()
    if f is not None and f.get_path():
        path = f.get_path()
        stem = os.path.splitext(os.path.basename(path))[0]
        return os.path.join(os.path.dirname(path), stem + " smart objects")
    return os.path.join(Gimp.directory(), "gimp-smart-objects")


def unique_path(folder, name, ext=".xcf", reserved=None):
    reserved = reserved or set()
    base = os.path.join(folder, safe_name(name))
    path, n = base + ext, 2
    while os.path.exists(path) or os.path.normcase(os.path.abspath(path)) in reserved:
        path, n = "%s %d%s" % (base, n, ext), n + 1
    return path


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def layer_bounds(layers):
    x1 = y1 = None
    x2 = y2 = None
    for lyr in layers:
        _ok, x, y = lyr.get_offsets()
        w, h = lyr.get_width(), lyr.get_height()
        x1 = x if x1 is None else min(x1, x)
        y1 = y if y1 is None else min(y1, y)
        x2 = x + w if x2 is None else max(x2, x + w)
        y2 = y + h if y2 is None else max(y2, y + h)
    return x1, y1, x2 - x1, y2 - y1


def _iter_all_layers(layers):
    for layer in layers:
        yield layer
        if isinstance(layer, Gimp.GroupLayer):
            yield from _iter_all_layers(layer.get_children())


def read_meta(layer):
    p = layer.get_parasite(PARASITE_META)
    if p is None:
        return None
    raw = bytes(p.get_data())
    # Prefer raw UTF-8 JSON (current format)
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        pass
    # Backward compatibility: legacy base64-encoded JSON
    try:
        return json.loads(base64.b64decode(raw).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return None


def write_meta(layer, meta):
    meta_json = json.dumps(meta, separators=(",", ":")).encode("utf-8")
    met = Gimp.Parasite.new(PARASITE_META, _PERSISTENT, meta_json)
    return layer.attach_parasite(met)


def _decompress_to_file(comp, path):
    """Decompress zlib payload into path atomically.

    The payload is written to a temporary file in the same directory and moved
    into place, so a truncated payload or an IO error never leaves a partial
    file behind. Returns True only when the whole payload was consumed."""
    decompressor = zlib.decompressobj()
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".smart-object-tmp-", dir=parent or None)
    try:
        with os.fdopen(fd, "wb") as fh:
            for i in range(0, len(comp), 1024 * 1024):
                fh.write(decompressor.decompress(comp[i : i + 1024 * 1024]))
            fh.write(decompressor.flush())
        if not decompressor.eof or decompressor.unused_data:
            raise zlib.error("zlib stream is truncated or has trailing garbage")
        os.replace(tmp, path)
        return True
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def extract_contents_stream(layer, path):
    p = layer.get_parasite(PARASITE_SOURCE)
    if p is None:
        return False
    raw = bytes(p.get_data())

    # Both current and legacy payloads are base64-encoded zlib; raw zlib is
    # tried as a fallback for parasites written by an earlier raw build.
    candidates = []
    try:
        candidates.append(base64.b64decode(raw, validate=True))
    except (ValueError, binascii.Error):
        pass
    candidates.append(raw)

    for comp in candidates:
        try:
            if _decompress_to_file(comp, path):
                return True
        except (zlib.error, OSError) as e:
            _log_error(f"extract_contents_stream({path})", e)
    return False


def _encode_disk_file(path):
    """Hash, zlib-compress and base64-encode a contents file in a single pass.

    Returns (sha256_hex, b64_payload, mtime_ns); mtime_ns is None when the
    file cannot be stat'ed."""
    h = hashlib.sha256()
    compressor = zlib.compressobj(6)
    buf = io.BytesIO()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            buf.write(compressor.compress(chunk))
    buf.write(compressor.flush())
    try:
        mtime_ns = os.stat(path).st_mtime_ns
    except OSError:
        mtime_ns = None
    return h.hexdigest(), base64.b64encode(buf.getvalue()), mtime_ns


def _embed_layer_encoded(layer, meta, sha, b64, mtime_ns):
    """Attach a pre-encoded parasite to layer and record the new meta."""
    new_meta = dict(meta)
    new_meta["sha256"] = sha
    new_meta["src_encoding"] = "base64-zlib"
    if mtime_ns is not None:
        new_meta["disk_mtime_ns"] = mtime_ns
    new_meta["updated"] = int(time.time())

    # The pygi parasite binding cannot carry bytes >= 0x80 ("N not in range
    # -128 to 127"), so the payload is base64-encoded (pure ASCII).
    src = Gimp.Parasite.new(PARASITE_SOURCE, _PERSISTENT, b64)
    if not layer.attach_parasite(src):
        return False
    return write_meta(layer, new_meta)


def embed_contents_stream(layer, path, meta, shared=None):
    """Embed disk file as a base64-zlib PERSISTENT parasite and record sha256 + disk_mtime_ns.

    Pass shared=(sha, b64, mtime_ns) from _encode_disk_file(path) to attach the
    same payload to several layers created from the same file."""
    if shared is None:
        sha, b64, mtime_ns = _encode_disk_file(path)
    else:
        sha, b64, mtime_ns = shared
    return _embed_layer_encoded(layer, meta, sha, b64, mtime_ns)


def sync_smart_objects(image):
    """Sync smart objects in image with their disk files: re-embed the parasite
    (both modes) so the XCF keeps a portable copy of the live render."""
    for layer in _iter_all_layers(image.get_layers()):
        try:
            if not isinstance(layer, Gimp.LinkLayer):
                continue
            meta = read_meta(layer)
            if not meta:
                continue
            f = layer.get_file()
            path = f.get_path() if f else None
            if not path or not os.path.exists(path):
                continue
            embed_contents_stream(layer, path, meta)
        except Exception as e:
            _log_error("sync_smart_objects", e)
            continue


def _is_writable_target(path):
    """Check if path's parent (or nearest existing ancestor) is writable on this host."""
    if not path:
        return False
    # Reject foreign Windows drive paths on POSIX or malformed paths
    if os.name != "nt" and re.match(r"^[A-Za-z]:[\\/]", path):
        return False
    cur = os.path.dirname(os.path.abspath(path))
    while cur and not os.path.exists(cur):
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        cur = parent
    return bool(cur and os.path.isdir(cur) and os.access(cur, os.W_OK))


def _resolve_restore_target(image, layer, orig_path, used_paths, expected_hash=None):
    """Determine a valid local path to extract an embedded smart object to.

    Returns orig_path if valid & writable on this machine and not already
    claimed by another layer in this pass; otherwise a path inside
    contents_dir(image). An existing candidate there is only reused when its
    content matches expected_hash (we can never overwrite a file we cannot
    verify); otherwise a fresh unique path is returned."""
    if orig_path and _is_writable_target(orig_path):
        norm = os.path.normcase(os.path.abspath(orig_path))
        if norm not in used_paths:
            return orig_path

    folder = contents_dir(image)
    os.makedirs(folder, exist_ok=True)
    base_file = _portable_basename(orig_path)
    stem, ext = os.path.splitext(base_file) if base_file else (layer.get_name(), ".xcf")
    if not ext:
        ext = ".xcf"
    candidate = os.path.join(folder, (stem or safe_name(layer.get_name())) + ext)
    if (
        expected_hash is not None
        and os.path.exists(candidate)
        and file_sha256(candidate) == expected_hash
        and os.path.normcase(os.path.abspath(candidate)) not in used_paths
    ):
        # An identical, verified file is already available; point at it.
        return candidate
    return unique_path(folder, stem or layer.get_name(), ext=ext, reserved=used_paths)


def restore(image):
    """Restore smart object files on image open (portable across machines/OSes).

    - Embedded mode: the parasite is the single source of truth; extracts to disk
      (repointing LinkLayer if the original machine's path is invalid locally).
    - Linked mode: the disk file is the live source; if missing at orig_path,
      checks contents_dir(image) for a relocated file of the same name, then
      re-creates it from the embedded parasite."""
    used_paths = set()
    image.undo_freeze()
    try:
        missing = []
        for layer in _iter_all_layers(image.get_layers()):
            try:
                if not isinstance(layer, Gimp.LinkLayer):
                    continue
                meta = read_meta(layer)
                if not meta:
                    continue
                mode = meta.get("mode", "linked")
                f = layer.get_file()
                orig_path = f.get_path() if f else None
                restored = False

                if mode != "embedded":
                    if orig_path and os.path.exists(orig_path):
                        used_paths.add(os.path.normcase(os.path.abspath(orig_path)))
                        restored = True
                        continue

                    # Check if user moved the project + smart objects folder to another machine
                    base_file = _portable_basename(orig_path)
                    if base_file:
                        relocated = os.path.join(contents_dir(image), base_file)
                        if (
                            os.path.exists(relocated)
                            and os.path.normcase(os.path.abspath(relocated)) not in used_paths
                        ):
                            layer.set_file(Gio.File.new_for_path(relocated))
                            used_paths.add(os.path.normcase(os.path.abspath(relocated)))
                            restored = True
                            continue

                    # Legacy fallback: if a linked layer still carries PARASITE_SOURCE
                    if layer.get_parasite(PARASITE_SOURCE) is not None:
                        expected_hash = meta.get("sha256")
                        target_path = _resolve_restore_target(
                            image, layer, orig_path, used_paths, expected_hash
                        )
                        if (
                            expected_hash
                            and os.path.exists(target_path)
                            and file_sha256(target_path) == expected_hash
                        ):
                            # The folder already holds identical content; point at it
                            if target_path != orig_path:
                                layer.set_file(Gio.File.new_for_path(target_path))
                            used_paths.add(os.path.normcase(os.path.abspath(target_path)))
                            restored = True
                            continue
                        if extract_contents_stream(layer, target_path):
                            if target_path != orig_path:
                                layer.set_file(Gio.File.new_for_path(target_path))
                            used_paths.add(os.path.normcase(os.path.abspath(target_path)))
                            restored = True
                    if not restored:
                        missing.append(layer)
                    continue

                # Embedded mode
                expected_hash = meta.get("sha256")
                if orig_path and os.path.exists(orig_path):
                    if file_sha256(orig_path) == expected_hash:
                        used_paths.add(os.path.normcase(os.path.abspath(orig_path)))
                        restored = True
                        continue
                    # Disk file changed since the parasite was written: if it
                    # is newer than the parasite, it is the live source —
                    # re-embed the parasite from it instead of extracting over it.
                    disk_mtime_ns = meta.get("disk_mtime_ns")
                    if disk_mtime_ns is not None and os.stat(orig_path).st_mtime_ns > disk_mtime_ns:
                        try:
                            ok = embed_contents_stream(layer, orig_path, meta)
                        except Exception as e:
                            _log_error(f"restore embed {layer.get_name()} ({orig_path})", e)
                            ok = None
                        if ok is False:
                            _log_error(f"restore embed {layer.get_name()} ({orig_path})", "embed_contents_stream returned falsy")
                        # The disk file is newer than the parasite and is the
                        # live source; never overwrite it with the stale parasite.
                        used_paths.add(os.path.normcase(os.path.abspath(orig_path)))
                        restored = True
                        continue

                target_path = _resolve_restore_target(image, layer, orig_path, used_paths, expected_hash)
                if (
                    expected_hash
                    and os.path.exists(target_path)
                    and file_sha256(target_path) == expected_hash
                ):
                    if target_path != orig_path:
                        layer.set_file(Gio.File.new_for_path(target_path))
                    used_paths.add(os.path.normcase(os.path.abspath(target_path)))
                    restored = True
                    continue

                # Never overwrite another smart object's freshly-restored file
                norm_target = os.path.normcase(os.path.abspath(target_path))
                if norm_target in used_paths:
                    folder = contents_dir(image)
                    base_file = _portable_basename(orig_path)
                    stem, ext = os.path.splitext(base_file) if base_file else (layer.get_name(), ".xcf")
                    target_path = unique_path(folder, stem or layer.get_name(), ext=ext or ".xcf", reserved=used_paths)

                if extract_contents_stream(layer, target_path):
                    if target_path != orig_path:
                        layer.set_file(Gio.File.new_for_path(target_path))
                    used_paths.add(os.path.normcase(os.path.abspath(target_path)))
                    restored = True
                    new_meta = dict(meta)
                    try:
                        new_meta["disk_mtime_ns"] = os.stat(target_path).st_mtime_ns
                        write_meta(layer, new_meta)
                    except OSError:
                        pass
                if not restored:
                    missing.append(layer)
            except Exception as e:
                _log_error(f"restore layer {layer.get_name()}", e)
                continue
        if missing:
            names = ", ".join(layer.get_name() for layer in missing)
            Gimp.message(
                _("Smart object(s) missing contents: %s\n\nLayer > Smart Object > Relink to File... to fix.") % names
            )
    finally:
        image.undo_thaw()


def top_level_selection(image):
    selected = list(image.get_selected_layers())
    ids = {lyr.get_id() for lyr in selected}

    def inside_selected_group(lyr):
        p = lyr.get_parent()
        while p is not None:
            if p.get_id() in ids:
                return True
            p = p.get_parent()
        return False

    layers = [lyr for lyr in selected if not inside_selected_group(lyr)]

    def stack_key(lyr):
        key, item = [], lyr
        while item is not None:
            key.insert(0, image.get_item_position(item))
            item = item.get_parent()
        return key

    return sorted(layers, key=stack_key)


def convert(procedure, image, mode="linked"):
    layers = top_level_selection(image)
    if not layers:
        return error(procedure, _("Select the layer(s) to turn into a smart object."))
    parent = layers[0].get_parent()
    if any((lyr.get_parent() and lyr.get_parent().get_id()) != (parent and parent.get_id()) for lyr in layers):
        return error(procedure, _("The selected layers must be in the same group."))

    bx, by, bw, bh = layer_bounds(layers)
    if bw <= 0 or bh <= 0:
        return error(procedure, _("The selected layers have zero width or height."))

    name = layers[0].get_name() if len(layers) == 1 else "Smart Object"
    folder = contents_dir(image)
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError as e:
        return error(procedure, _("Could not create folder %s: %s") % (folder, e))
    path = unique_path(folder, name)

    # Preserve single-layer blend mode, opacity, and visibility on the outer LinkLayer
    single_layer = len(layers) == 1
    orig_mode = layers[0].get_mode() if single_layer else Gimp.LayerMode.NORMAL
    orig_opacity = layers[0].get_opacity() if single_layer else 100.0
    orig_visible = layers[0].get_visible() if single_layer else True

    contents = Gimp.Image.new_with_precision(bw, bh, image.get_base_type(), image.get_precision())
    try:
        res = image.get_resolution()
        if res[0]:
            contents.set_resolution(res.xresolution, res.yresolution)
        profile = image.get_color_profile()
        if profile is not None:
            contents.set_color_profile(profile)
        contents.undo_disable()
        for lyr in reversed(layers):
            copy = Gimp.Layer.new_from_drawable(lyr, contents)
            contents.insert_layer(copy, None, 0)
            _ok, x, y = lyr.get_offsets()
            copy.set_offsets(x - bx, y - by)
            copy.set_name(lyr.get_name())
            if single_layer:
                copy.set_mode(Gimp.LayerMode.NORMAL)
                copy.set_opacity(100.0)
                copy.set_visible(True)
        if not Gimp.file_save(Gimp.RunMode.NONINTERACTIVE, contents, Gio.File.new_for_path(path), None):
            return error(procedure, _("Could not save the contents file: %s") % path)
    finally:
        contents.delete()

    image.undo_group_start()
    try:
        link = Gimp.LinkLayer.new(image, Gio.File.new_for_path(path))
        if link is None:
            raise RuntimeError(_("GIMP could not create a link layer for %s") % path)
        image.insert_layer(link, parent, image.get_item_position(layers[0]))
        link.set_offsets(bx, by)
        link.set_name(name)
        link.set_mode(orig_mode)
        link.set_opacity(orig_opacity)
        link.set_visible(orig_visible)

        for lyr in layers:
            image.remove_layer(lyr)
        image.set_selected_layers([link])

        meta = {
            "name": name,
            "created": int(time.time()),
            "bounds": [bx, by, bw, bh],
            "mode": mode,
        }
        try:
            # Both modes carry the parasite: it is the portable copy of the live
            # render (the watcher keeps it tracking the file).
            if not embed_contents_stream(link, path, meta):
                Gimp.message(_("Could not embed the smart object contents in this XCF."))
        except Exception as e:
            _log_error("convert attach metadata", e)
            Gimp.message(_("Could not attach smart object metadata."))
    finally:
        image.undo_group_end()
    Gimp.displays_flush()
    return success(procedure)


def selected_link(image):
    layers = image.get_selected_layers()
    if len(layers) != 1 or not isinstance(layers[0], Gimp.LinkLayer):
        return None
    return layers[0]


def embed_linked(procedure, image):
    link = selected_link(image)
    if link is None:
        return error(procedure, _("Select one smart object (a link layer) first."))
    if link.is_rasterized():
        return error(procedure, _("This layer was rasterized: it no longer shows a file."))
    meta = read_meta(link)
    if not meta:
        return error(procedure, _("This layer is not a smart object."))
    if meta.get("mode", "linked") == "embedded":
        return error(procedure, _("This smart object is already embedded."))
    f = link.get_file()
    path = f.get_path() if f else None
    if not path or not os.path.exists(path):
        return error(procedure, _("The contents file is missing: %s") % (path or "?"))
    meta = dict(meta)
    meta["mode"] = "embedded"
    try:
        if not embed_contents_stream(link, path, meta):
            return error(procedure, _("Could not embed the smart object contents in this XCF."))
    except Exception as e:
        return error(procedure, str(e))
    Gimp.displays_flush()
    return success(procedure)


def unembed(procedure, image):
    """Switch an embedded smart object back to linked mode, keeping the portable-copy parasite."""
    link = selected_link(image)
    if link is None:
        return error(procedure, _("Select one smart object (a link layer) first."))
    if link.is_rasterized():
        return error(procedure, _("This layer was rasterized: it no longer shows a file."))
    meta = read_meta(link)
    if not meta:
        return error(procedure, _("This layer is not a smart object."))
    if meta.get("mode", "linked") == "linked":
        return error(procedure, _("This smart object is already in linked mode."))
    f = link.get_file()
    path = f.get_path() if f else None
    if not path:
        return error(procedure, _("The smart object has no target file path."))
    if not os.path.exists(path):
        target_path = _resolve_restore_target(image, link, path, set(), meta.get("sha256"))
        if not extract_contents_stream(link, target_path):
            return error(procedure, _("Could not extract contents to disk before unembedding."))
        if target_path != path:
            link.set_file(Gio.File.new_for_path(target_path))
            path = target_path
    new_meta = dict(meta)
    new_meta["mode"] = "linked"
    try:
        if not embed_contents_stream(link, path, new_meta):
            # Re-embedding failed: drop the parasite (it could hold stale bytes)
            # and keep honest meta.
            link.detach_parasite(PARASITE_SOURCE)
            new_meta["sha256"] = file_sha256(path)
            new_meta["disk_mtime_ns"] = os.stat(path).st_mtime_ns
            new_meta["updated"] = int(time.time())
            write_meta(link, new_meta)
    except Exception as e:
        _log_error("unembed re-embed", e)
        link.detach_parasite(PARASITE_SOURCE)
        new_meta["sha256"] = file_sha256(path)
        new_meta["disk_mtime_ns"] = os.stat(path).st_mtime_ns
        new_meta["updated"] = int(time.time())
        write_meta(link, new_meta)
    Gimp.displays_flush()
    return success(procedure)


def hint_flag():
    return os.path.join(Gimp.directory(), "smart-object-edit-hint-off")


def show_edit_hint(image):
    if os.path.exists(hint_flag()):
        return
    gi.require_version("GimpUi", "3.0")
    gi.require_version("Gtk", "3.0")
    from gi.repository import GimpUi, Gtk

    GimpUi.init("smart-objects")
    dialog = Gtk.MessageDialog(
        message_type=Gtk.MessageType.INFO,
        buttons=Gtk.ButtonsType.OK,
        text=_("After editing the contents, choose File > Save to commit the changes. Those changes will be reflected upon returning to %s.") % image.get_name(),
    )
    try:
        dialog.set_title(_("Smart Objects"))
        icon = Gtk.Image.new_from_icon_name("dialog-information", Gtk.IconSize.DIALOG)
        dialog.set_image(icon)
        icon.show()
        dialog.set_keep_above(True)
        again = Gtk.CheckButton.new_with_label(_("Don't show again"))
        dialog.get_message_area().pack_start(again, False, False, 6)
        again.show()
        dialog.run()
        if again.get_active():
            try:
                open(hint_flag(), "w").close()
            except OSError:
                pass
    finally:
        dialog.destroy()


def open_contents(procedure, f, link, image, run_mode):
    if f is None or not f.query_exists(None):
        return error(procedure, _("The smart object file is missing: %s") % (f.get_path() if f else "?"))
    for img in Gimp.get_images():
        xf = img.get_xcf_file() or img.get_file()
        if xf is not None and xf.equal(f):
            Gimp.message(_('The contents of "%s" are already open in another tab.') % link.get_name())
            return success(procedure)
    if run_mode == Gimp.RunMode.INTERACTIVE:
        show_edit_hint(image)
    contents = Gimp.file_load(Gimp.RunMode.INTERACTIVE, f)
    if contents is None:
        return error(procedure, _("Could not load the contents file: %s") % (f.get_path() or "?"))
    Gimp.Display.new(contents)
    if not (f.get_path() or "").lower().endswith(".xcf"):
        Gimp.message(
            _('This smart object shows "%s". Use File > Overwrite (not Save) after editing so the link layer updates.') % os.path.basename(f.get_path() or "")
        )
    return success(procedure)


def edit(procedure, image, run_mode):
    link = selected_link(image)
    if link is None:
        return error(procedure, _("Select one smart object (a link layer) first."))
    if link.is_rasterized():
        return error(procedure, _("This layer was rasterized: it no longer shows a file."))
    meta = read_meta(link)
    f = link.get_file()
    if f is not None and meta:
        path = f.get_path()
        if path and os.path.exists(path):
            try:
                if file_sha256(path) != meta.get("sha256"):
                    embed_contents_stream(link, path, meta)
            except Exception as e:
                _log_error("edit sync embedded", e)
        else:
            target_path = _resolve_restore_target(
                image, link, path, set(), meta.get("sha256") if meta else None
            )
            if extract_contents_stream(link, target_path):
                if target_path != path:
                    link.set_file(Gio.File.new_for_path(target_path))
                    f = link.get_file()
    return open_contents(procedure, f, link, image, run_mode)


def replace(procedure, image, config):
    link = selected_link(image)
    if link is None:
        return error(procedure, _("Select one smart object (a link layer) first."))
    f = config.get_property("file")
    if f is None:
        return error(procedure, _("No file chosen."))
    new_path = f.get_path()
    image.undo_group_start()
    try:
        _set_link_file(link, f)
        meta = read_meta(link)
        if meta:
            # Pointing at an external file switches the smart object to linked
            # mode (the file is the live source); keep the parasite as a portable
            # copy of the live render. If the new file cannot be embedded, drop
            # the parasite (it would hold the OLD file's bytes) and keep honest
            # meta.
            new_meta = dict(meta)
            new_meta["mode"] = "linked"
            embedded = False
            if new_path and os.path.exists(new_path):
                try:
                    embedded = bool(embed_contents_stream(link, new_path, new_meta))
                except Exception:
                    embedded = False
            if not embedded:
                link.detach_parasite(PARASITE_SOURCE)
                new_meta["sha256"] = ""
                new_meta["disk_mtime_ns"] = 0
                new_meta["updated"] = int(time.time())
                write_meta(link, new_meta)
    finally:
        image.undo_group_end()
    Gimp.displays_flush()
    return success(procedure)


def relink(procedure, image, config):
    """Relink the selected smart object to another file, keeping its mode."""
    link = selected_link(image)
    if link is None:
        return error(procedure, _("Select one smart object (a link layer) first."))
    if link.is_rasterized():
        return error(procedure, _("This layer was rasterized: it no longer shows a file."))
    meta = read_meta(link)
    if not meta:
        return error(procedure, _("This layer is not a smart object."))
    f = config.get_property("file")
    if f is None:
        return error(procedure, _("No file chosen."))
    new_path = f.get_path()
    image.undo_group_start()
    try:
        _set_link_file(link, f)
        # Unlike replace, the mode is kept: an embedded smart object stays
        # embedded (the parasite is refreshed from the new file), a linked
        # one stays linked. If the new file cannot be embedded, drop the
        # parasite and keep honest meta (sha256 empty).
        new_meta = dict(meta)
        embedded = False
        if new_path and os.path.exists(new_path):
            try:
                embedded = bool(embed_contents_stream(link, new_path, new_meta))
            except Exception:
                embedded = False
        if not embedded:
            link.detach_parasite(PARASITE_SOURCE)
            new_meta["sha256"] = ""
            new_meta["disk_mtime_ns"] = 0
            new_meta["updated"] = int(time.time())
            write_meta(link, new_meta)
    finally:
        image.undo_group_end()
    Gimp.displays_flush()
    return success(procedure)


def export_contents(procedure, image, config):
    link = selected_link(image)
    if link is None:
        return error(procedure, _("Select one smart object (a link layer) first."))
    dest_file = config.get_property("file")
    if dest_file is None or not dest_file.get_path():
        return error(procedure, _("No destination file chosen."))
    dest_path = dest_file.get_path()

    src_f = link.get_file()
    src_path = src_f.get_path() if src_f else None
    meta = read_meta(link)

    if meta and meta.get("mode", "linked") == "embedded" and link.get_parasite(PARASITE_SOURCE) is not None:
        if not extract_contents_stream(link, dest_path):
            return error(procedure, _("Could not extract embedded contents to %s") % dest_path)
    elif src_path and os.path.exists(src_path):
        try:
            parent = os.path.dirname(dest_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            shutil.copy2(src_path, dest_path)
        except OSError as e:
            return error(procedure, _("Could not copy contents file: %s") % e)
    else:
        return error(procedure, _("No smart object contents found to export."))

    return success(procedure)


def duplicate_independent(procedure, image):
    """New Smart Object via Copy: creates an independent copy with its own file & parasite."""
    link = selected_link(image)
    if link is None:
        return error(procedure, _("Select one smart object (a link layer) first."))
    if link.is_rasterized():
        return error(procedure, _("This layer was rasterized: it no longer shows a file."))

    meta = read_meta(link) or {"mode": "linked"}
    mode = meta.get("mode", "linked")
    f = link.get_file()
    src_path = f.get_path() if f else None
    ext = os.path.splitext(_portable_basename(src_path))[1] if src_path else ".xcf"
    if not ext:
        ext = ".xcf"

    folder = contents_dir(image)
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError as e:
        return error(procedure, _("Could not create folder %s: %s") % (folder, e))

    new_name = link.get_name() + " copy"
    new_path = unique_path(folder, new_name, ext=ext)

    if mode == "embedded" and link.get_parasite(PARASITE_SOURCE) is not None:
        if not extract_contents_stream(link, new_path):
            return error(procedure, _("Could not extract embedded contents."))
    elif src_path and os.path.exists(src_path):
        try:
            shutil.copy2(src_path, new_path)
        except OSError as e:
            return error(procedure, _("Could not copy contents file: %s") % e)
    else:
        return error(procedure, _("The smart object source file is missing."))

    image.undo_group_start()
    try:
        # Prefer a copy so the new layer keeps its non-destructive transforms,
        # layer mask and NDE filters; fall back to a fresh link if the copy
        # or re-pointing the new file fails.
        new_link = None
        if hasattr(link, "copy"):
            try:
                new_link = link.copy()
            except Exception:
                new_link = None
        if new_link is not None:
            try:
                _set_link_file(new_link, Gio.File.new_for_path(new_path))
            except Exception:
                new_link = None
        if new_link is None:
            new_link = Gimp.LinkLayer.new(image, Gio.File.new_for_path(new_path))
            if new_link is None:
                raise RuntimeError(_("GIMP could not create a link layer for %s") % new_path)
        parent = link.get_parent()
        pos = image.get_item_position(link)
        image.insert_layer(new_link, parent, pos)
        _ok, bx, by = link.get_offsets()
        new_link.set_offsets(bx, by)
        new_link.set_name(new_name)
        new_link.set_mode(link.get_mode())
        new_link.set_opacity(link.get_opacity())
        new_link.set_visible(link.get_visible())
        image.set_selected_layers([new_link])

        new_meta = {
            "name": new_name,
            "created": int(time.time()),
            "bounds": meta.get("bounds", [bx, by, new_link.get_width(), new_link.get_height()]),
            "mode": mode,
        }
        # Both modes carry the portable-copy parasite.
        embed_contents_stream(new_link, new_path, new_meta)
    finally:
        image.undo_group_end()
    Gimp.displays_flush()
    return success(procedure)


def _make_unique_source(link, src_path, meta):
    """Choose the contents source for make_unique in embedded mode.

    Returns "disk" when the disk file exists, is newer than the parasite
    (mtime_ns > meta["disk_mtime_ns"]) and its hash differs from
    meta["sha256"]; otherwise "parasite".
    """
    if not src_path or not os.path.exists(src_path):
        return "parasite"
    disk_mtime_ns = meta.get("disk_mtime_ns")
    if disk_mtime_ns is None:
        return "parasite"
    try:
        mtime = os.stat(src_path).st_mtime_ns
    except OSError:
        return "parasite"
    if mtime <= disk_mtime_ns:
        return "parasite"
    if file_sha256(src_path) != meta.get("sha256"):
        return "disk"
    return "parasite"


def make_unique(procedure, image):
    """Give the selected smart object its own copy of the contents file, detaching
    it from any other link layer showing the same file."""
    link = selected_link(image)
    if link is None:
        return error(procedure, _("Select one smart object (a link layer) first."))
    if link.is_rasterized():
        return error(procedure, _("This layer was rasterized: it no longer shows a file."))

    f = link.get_file()
    src_path = f.get_path() if f else None
    if not src_path:
        return error(procedure, _("This layer has no file; cannot make it unique."))
    norm_src = os.path.normcase(os.path.abspath(src_path))

    shared = False
    for other_image in Gimp.get_images():
        for other_link in _iter_all_layers(other_image.get_layers()):
            if other_link.get_id() == link.get_id():
                continue
            if not isinstance(other_link, Gimp.LinkLayer):
                continue
            other_f = other_link.get_file()
            other_path = other_f.get_path() if other_f else None
            if other_path and os.path.normcase(os.path.abspath(other_path)) == norm_src:
                shared = True
                break
        if shared:
            break
    if not shared:
        return error(procedure, _("This smart object is not shared with another layer."))

    meta = read_meta(link) or {"mode": "linked"}
    mode = meta.get("mode", "linked")
    ext = os.path.splitext(_portable_basename(src_path))[1] if src_path else ".xcf"
    if not ext:
        ext = ".xcf"
    folder = contents_dir(image)
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError as e:
        return error(procedure, _("Could not create folder %s: %s") % (folder, e))

    new_path = unique_path(folder, link.get_name(), ext=ext)

    if mode == "embedded" and link.get_parasite(PARASITE_SOURCE) is not None:
        if _make_unique_source(link, src_path, meta) == "disk":
            try:
                shutil.copy2(src_path, new_path)
            except OSError as e:
                return error(procedure, _("Could not copy contents file: %s") % e)
        elif not extract_contents_stream(link, new_path):
            return error(procedure, _("Could not extract embedded contents."))
    elif src_path and os.path.exists(src_path):
        try:
            shutil.copy2(src_path, new_path)
        except OSError as e:
            return error(procedure, _("Could not copy contents file: %s") % e)
    elif link.get_parasite(PARASITE_SOURCE) is not None:
        if not extract_contents_stream(link, new_path):
            return error(procedure, _("Could not extract embedded contents."))
    else:
        return error(procedure, _("The smart object source file is missing."))

    old_src = link.get_parasite(PARASITE_SOURCE)
    old_src_bytes = bytes(old_src.get_data()) if old_src is not None else None

    image.undo_group_start()
    try:
        _set_link_file(link, Gio.File.new_for_path(new_path))
        if not embed_contents_stream(link, new_path, meta):
            raise RuntimeError(_("Could not embed the smart object contents in this XCF."))
    except Exception:
        # Remove the file created by this call (best effort) and revert the
        # layer to the old file and meta (best effort), then re-raise.
        try:
            os.remove(new_path)
        except OSError:
            pass
        try:
            if src_path:
                link.set_file(Gio.File.new_for_path(src_path))
        except Exception:
            pass
        try:
            link.detach_parasite(PARASITE_SOURCE)
            if old_src_bytes is not None:
                src = Gimp.Parasite.new(PARASITE_SOURCE, _PERSISTENT, old_src_bytes)
                link.attach_parasite(src)
        except Exception:
            pass
        try:
            write_meta(link, meta)
        except Exception:
            pass
        raise
    finally:
        image.undo_group_end()
    Gimp.displays_flush()
    return success(procedure)


def unpack_to_layers(procedure, image):
    """Unpack / Convert to Layers: replaces the Smart Object with a GroupLayer containing its layers."""
    link = selected_link(image)
    if link is None:
        return error(procedure, _("Select one smart object (a link layer) first."))
    if link.is_rasterized():
        return error(procedure, _("This layer was rasterized: it no longer shows a file."))

    meta = read_meta(link)
    f = link.get_file()
    path = f.get_path() if f else None
    mode = (meta or {}).get("mode", "linked")
    expected_hash = (meta or {}).get("sha256")

    # The contents source follows the mode, like restore()/edit(): linked mode
    # keeps the disk file as the live source, embedded mode takes the parasite
    # (the portable copy) whenever the disk file is missing or out of sync.
    temp_extracted = None
    if (
        path
        and os.path.exists(path)
        and (mode != "embedded" or (expected_hash is not None and file_sha256(path) == expected_hash))
    ):
        contents_source = path
    else:
        if not (meta and link.get_parasite(PARASITE_SOURCE) is not None):
            return error(procedure, _("The smart object file is missing: %s") % (path or "?"))
        target_path = _resolve_restore_target(image, link, path or "", set(), expected_hash)
        pre_existed = os.path.exists(target_path)
        if not extract_contents_stream(link, target_path):
            return error(procedure, _("Could not extract smart object contents."))
        contents_source = target_path
        # Only the file we materialized for the unpack is removed afterwards;
        # a file that already existed must be left alone.
        temp_extracted = None if pre_existed else target_path

    contents = Gimp.file_load(Gimp.RunMode.NONINTERACTIVE, Gio.File.new_for_path(contents_source))
    if contents is None:
        if temp_extracted:
            os.remove(temp_extracted)
        return error(procedure, _("Could not load the contents file: %s") % contents_source)

    transformed = link.get_width() != contents.get_width() or link.get_height() != contents.get_height()

    image.undo_group_start()
    try:
        _ok, bx, by = link.get_offsets()
        parent = link.get_parent()
        pos = image.get_item_position(link)

        group = Gimp.GroupLayer.new(image, link.get_name())
        image.insert_layer(group, parent, pos)
        group.set_mode(link.get_mode())
        group.set_opacity(link.get_opacity())
        group.set_visible(link.get_visible())

        for lyr in reversed(contents.get_layers()):
            copy = Gimp.Layer.new_from_drawable(lyr, image)
            image.insert_layer(copy, group, 0)
            _ok2, lx, ly = lyr.get_offsets()
            copy.set_offsets(bx + lx, by + ly)
            copy.set_name(lyr.get_name())

        image.remove_layer(link)
        image.set_selected_layers([group])
    finally:
        contents.delete()
        image.undo_group_end()
        if temp_extracted:
            try:
                os.remove(temp_extracted)
            except OSError:
                pass

    Gimp.displays_flush()
    if transformed:
        Gimp.message(
            _("Smart Object unpacked at its original internal size (%dx%d). Non-destructive transforms (scale/rotation) applied to the link layer were not transferred to the unpacked layers (press Ctrl+Z to undo).")
            % (contents.get_width(), contents.get_height())
        )
    return success(procedure)


def show_info(procedure, image):
    lines = []
    for layer in _iter_all_layers(image.get_layers()):
        if not isinstance(layer, Gimp.LinkLayer):
            continue
        meta = read_meta(layer)
        f = layer.get_file()
        path = f.get_path() if f else "?"
        exists = _("OK") if (path and os.path.exists(path)) else _("MISSING")
        if meta:
            mode = meta.get("mode", "linked").upper()
            lines.append(_("- %s [%s | %s]\n  %s") % (layer.get_name(), mode, exists, path))
        else:
            lines.append(_("- %s [PLAIN LINK | %s]\n  %s") % (layer.get_name(), exists, path))

    if not lines:
        Gimp.message(_("No Smart Objects or Link Layers found in this image."))
    else:
        Gimp.message(_("Smart Objects in %s:\n\n%s") % (image.get_name(), "\n".join(lines)))
    return success(procedure)


def _confirm_cleanup(folder, candidates, is_shared_fallback):
    gi.require_version("GimpUi", "3.0")
    gi.require_version("Gtk", "3.0")
    from gi.repository import GimpUi, Gtk

    GimpUi.init("smart-objects")
    preview = "\n".join("• " + os.path.basename(p) for p in candidates[:12])
    if len(candidates) > 12:
        preview += _("\n• ... and %d more file(s)") % (len(candidates) - 12)

    warn = ""
    if is_shared_fallback:
        warn = _(
            "\n\nWARNING: This image is unsaved, so it uses the shared fallback folder. Files belonging to closed or other unsaved projects may be listed here!"
        )

    dialog = Gtk.MessageDialog(
        message_type=Gtk.MessageType.WARNING,
        buttons=Gtk.ButtonsType.NONE,
        text=_("Move %d unused file(s) to Trash?") % len(candidates),
    )
    try:
        dialog.set_title(_("Cleanup Smart Objects"))
        dialog.format_secondary_text(_("Folder: %s\n\n%s%s") % (folder, preview, warn))
        dialog.add_button(_("_Cancel"), Gtk.ResponseType.CANCEL)
        dialog.add_button(_("Move to _Trash"), Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        resp = dialog.run()
        return resp == Gtk.ResponseType.OK
    finally:
        dialog.destroy()


def cleanup_unused(procedure, image, run_mode):
    folder = contents_dir(image)
    if not os.path.isdir(folder):
        Gimp.message(_("No smart objects folder found to clean up."))
        return success(procedure)

    is_shared_fallback = _is_unsaved_image(image)
    referenced = set()
    for img in Gimp.get_images():
        for layer in _iter_all_layers(img.get_layers()):
            if isinstance(layer, Gimp.LinkLayer):
                f = layer.get_file()
                if f and f.get_path():
                    referenced.add(os.path.normcase(os.path.abspath(f.get_path())))
        xf = img.get_xcf_file() or img.get_file()
        if xf and xf.get_path():
            referenced.add(os.path.normcase(os.path.abspath(xf.get_path())))

    candidates = []
    for entry in sorted(os.listdir(folder)):
        full = os.path.abspath(os.path.join(folder, entry))
        if os.path.isfile(full) and os.path.normcase(full) not in referenced:
            candidates.append(full)

    if not candidates:
        Gimp.message(_("No unused files found in %s.") % folder)
        return success(procedure)

    if run_mode == Gimp.RunMode.INTERACTIVE:
        if not _confirm_cleanup(folder, candidates, is_shared_fallback):
            return procedure.new_return_values(Gimp.PDBStatusType.CANCEL, GLib.Error())

    trashed = 0
    deleted = 0
    for full in candidates:
        try:
            if Gio.File.new_for_path(full).trash(None):
                trashed += 1
                continue
        except GLib.Error:
            pass
        try:
            os.remove(full)
            deleted += 1
        except OSError as e:
            _log_error(f"cleanup remove {full}", e)

    Gimp.message(_("Cleanup finished in %s: %d moved to Trash, %d deleted.") % (folder, trashed, deleted))
    return success(procedure)


def save_sync(procedure, image):
    sync_smart_objects(image)
    xf = image.get_xcf_file()
    if xf is None or xf.get_path() is None:
        return error(procedure, _("Save the image as XCF first (File > Save As)."))
    if not Gimp.file_save(Gimp.RunMode.NONINTERACTIVE, image, xf, None):
        return error(procedure, _("Could not save the image: %s") % xf.get_path())
    image.clean_all()
    Gimp.displays_flush()
    return success(procedure)


def run_watcher(procedure, config, data):
    """Persistent background extension:
    1. Auto-restores smart object contents when a new image is opened.
    2. Watches smart object disk files and syncs changes into RAM parasites
       (both modes — the parasite is the portable copy)."""
    procedure.persistent_ready()
    procedure.get_plug_in().persistent_enable()

    seen_images = set()
    file_sigs = {}  # norm_p -> (sig, file_hash)
    pending_sigs = {}  # norm_p -> sig, waiting for the file to stabilize
    idle_ticks = 0

    def embed_path(norm_p, p, layers, sig):
        """Read/hash/encode once and sync every out-of-sync layer for this path."""
        file_sha = file_sha256(p)
        if all(meta.get("sha256") == file_sha for _, meta in layers):
            file_sigs[norm_p] = (sig, file_sha)
            pending_sigs.pop(norm_p, None)
            return True
        sha, b64, mtime_ns = _encode_disk_file(p)
        shared = (sha, b64, mtime_ns)
        all_ok = True
        for lyr, meta in layers:
            if meta.get("sha256") == sha:
                continue
            try:
                if not embed_contents_stream(lyr, p, meta, shared=shared):
                    all_ok = False
            except Exception as e:
                all_ok = False
                _log_error(f"watcher embed {p}", e)
        if all_ok:
            file_sigs[norm_p] = (sig, sha)
            pending_sigs.pop(norm_p, None)
        return True

    def poll_tick():
        nonlocal idle_ticks
        need_work = False
        try:
            current_imgs = Gimp.get_images()
            current_ids = set()
            active_paths = set()
            # Smart objects sharing one contents file (instances) must all
            # receive the same sync, so group layers by their file path.
            layers_by_path = {}  # norm_p -> (original_path, [(layer, meta)])

            for img in current_imgs:
                img_id = img.get_id()
                current_ids.add(img_id)
                if img_id not in seen_images:
                    seen_images.add(img_id)
                    restore(img)

                for lyr in _iter_all_layers(img.get_layers()):
                    if not isinstance(lyr, Gimp.LinkLayer):
                        continue
                    meta = read_meta(lyr)
                    if not meta:
                        continue
                    f = lyr.get_file()
                    p = f.get_path() if f else None
                    if not p or not os.path.exists(p):
                        continue

                    norm_p = os.path.normcase(os.path.abspath(p))
                    active_paths.add(norm_p)
                    layers_by_path.setdefault(norm_p, (p, []))[1].append((lyr, meta))

            for norm_p, (p, layers) in layers_by_path.items():
                try:
                    st = os.stat(p)
                    sig = (st.st_mtime_ns, st.st_size)
                    cached = file_sigs.get(norm_p)
                    if (
                        cached is not None
                        and cached[0] == sig
                        and all(meta.get("sha256") == cached[1] for _, meta in layers)
                    ):
                        pending_sigs.pop(norm_p, None)
                        continue

                    need_work = True
                    if cached is not None and cached[0] == sig:
                        # File unchanged since last tick: only layers are out of
                        # sync, so sync them immediately without debounce.
                        embed_path(norm_p, p, layers, sig)
                        continue

                    # File sig changed (or never cached): debounce a tick.
                    if pending_sigs.get(norm_p) != sig:
                        pending_sigs[norm_p] = sig
                        continue
                    embed_path(norm_p, p, layers, sig)
                except Exception as e:
                    _log_error(f"watcher sync {p}", e)

            for stale in list(pending_sigs.keys()):
                if stale not in active_paths:
                    pending_sigs.pop(stale, None)

            seen_images.intersection_update(current_ids)
            for stale_path in list(file_sigs.keys()):
                if stale_path not in active_paths:
                    file_sigs.pop(stale_path, None)

            if need_work or pending_sigs:
                idle_ticks = 0
            else:
                idle_ticks += 1
            GLib.timeout_add_seconds(3 if idle_ticks >= 5 else 1, poll_tick)
            return False
        except Exception as e:
            _log_error("watcher poll_tick", e)
            GLib.timeout_add_seconds(1, poll_tick)
            return False

    GLib.timeout_add_seconds(1, poll_tick)
    GLib.MainLoop().run()
    return success(procedure)


def run(procedure, run_mode, image, drawables, config, data):
    name = procedure.get_name()
    try:
        if name == CONVERT_PROC:
            return convert(procedure, image, "linked")
        if name == CONVERT_EMBEDDED_PROC:
            return convert(procedure, image, "embedded")
        if name == EMBED_PROC:
            return embed_linked(procedure, image)
        if name == UNEMBED_PROC:
            return unembed(procedure, image)
        if name == EDIT_PROC:
            return edit(procedure, image, run_mode)
        if name == DUPLICATE_PROC:
            return duplicate_independent(procedure, image)
        if name == UNPACK_PROC:
            return unpack_to_layers(procedure, image)
        if name == INFO_PROC:
            return show_info(procedure, image)
        if name == CLEANUP_PROC:
            return cleanup_unused(procedure, image, run_mode)
        if name == RESTORE_PROC:
            restore(image)
            return success(procedure)
        if name == SYNC_PROC:
            return save_sync(procedure, image)
        if name == MAKE_UNIQUE_PROC:
            return make_unique(procedure, image)

        if name in (REPLACE_PROC, RELINK_PROC, EXPORT_PROC):
            if run_mode == Gimp.RunMode.INTERACTIVE:
                gi.require_version("GimpUi", "3.0")
                from gi.repository import GimpUi

                GimpUi.init(name)
                dialog = GimpUi.ProcedureDialog(procedure=procedure, config=config)
                try:
                    dialog.fill(None)
                    ok = dialog.run()
                finally:
                    dialog.destroy()
                if not ok:
                    return procedure.new_return_values(Gimp.PDBStatusType.CANCEL, GLib.Error())
            if name == REPLACE_PROC:
                return replace(procedure, image, config)
            if name == RELINK_PROC:
                return relink(procedure, image, config)
            return export_contents(procedure, image, config)

        return error(procedure, _("Unknown procedure: %s") % name)
    except Exception as e:
        _log_error(f"run({name})", e)
        return error(procedure, str(e))


class SmartObjects(Gimp.PlugIn):
    def do_set_i18n(self, procname):
        return True, DOMAIN, "locale"

    def do_query_procedures(self):
        if not hasattr(Gimp, "LinkLayer"):
            return []
        return [
            CONVERT_PROC,
            CONVERT_EMBEDDED_PROC,
            EMBED_PROC,
            UNEMBED_PROC,
            EDIT_PROC,
            REPLACE_PROC,
            RELINK_PROC,
            MAKE_UNIQUE_PROC,
            EXPORT_PROC,
            DUPLICATE_PROC,
            UNPACK_PROC,
            SYNC_PROC,
            INFO_PROC,
            CLEANUP_PROC,
            RESTORE_PROC,
            WATCHER_PROC,
        ]

    def do_create_procedure(self, name):
        if name == WATCHER_PROC:
            procedure = Gimp.Procedure.new(self, name, Gimp.PDBProcType.PERSISTENT, run_watcher, None)
            procedure.set_attribution("GIMPhoto", "GIMPhoto and gimp-setup contributors", "2026")
            procedure.set_documentation(
                _("Smart Objects background watcher"),
                _("Auto-restores smart object contents on open and syncs parasites when contents change."),
                name,
            )
            return procedure

        procedure = Gimp.ImageProcedure.new(self, name, Gimp.PDBProcType.PLUGIN, run, None)
        procedure.set_image_types("*")
        procedure.set_attribution("GIMPhoto", "GIMPhoto and gimp-setup contributors", "2026")

        if name == CONVERT_PROC:
            procedure.set_sensitivity_mask(
                Gimp.ProcedureSensitivityMask.DRAWABLE | Gimp.ProcedureSensitivityMask.DRAWABLES
            )
            procedure.set_menu_label(_("_Convert to Linked Smart Object"))
            procedure.set_documentation(
                _("Turn the selected layers into a linked smart object"),
                _("Moves the selected layers into an XCF of their own and shows it through a link layer."),
                name,
            )
        elif name == CONVERT_EMBEDDED_PROC:
            procedure.set_sensitivity_mask(
                Gimp.ProcedureSensitivityMask.DRAWABLE | Gimp.ProcedureSensitivityMask.DRAWABLES
            )
            procedure.set_menu_label(_("_Convert to Smart Object"))
            procedure.set_documentation(
                _("Turn the selected layers into an embedded smart object"),
                _("Moves the selected layers into an XCF and embeds it inside the image as a persistent parasite."),
                name,
            )
        elif name == EMBED_PROC:
            procedure.set_sensitivity_mask(Gimp.ProcedureSensitivityMask.DRAWABLE)
            procedure.set_menu_label(_("_Embed Linked Data"))
            procedure.set_documentation(
                _("Embed a linked smart object's data inside the XCF"),
                _("Switches a linked smart object to embedded mode."),
                name,
            )
        elif name == UNEMBED_PROC:
            procedure.set_sensitivity_mask(Gimp.ProcedureSensitivityMask.DRAWABLE)
            procedure.set_menu_label(_("_Unembed (Convert to Linked)"))
            procedure.set_documentation(
                _("Convert an embedded smart object back to linked mode"),
                _("Extracts the contents to disk if needed and switches to linked mode. The XCF keeps a portable copy of the contents; the file next to the image is the live source."),
                name,
            )
        elif name == EDIT_PROC:
            procedure.set_sensitivity_mask(Gimp.ProcedureSensitivityMask.DRAWABLE)
            procedure.set_menu_label(_("_Edit Contents"))
            procedure.set_documentation(
                _("Open the contents of the selected smart object"),
                _("Opens the file of the selected link layer in a new tab; save it and the smart object updates."),
                name,
            )
        elif name == DUPLICATE_PROC:
            procedure.set_sensitivity_mask(Gimp.ProcedureSensitivityMask.DRAWABLE)
            procedure.set_menu_label(_("_New Smart Object via Copy"))
            procedure.set_documentation(
                _("Create an independent copy of the selected smart object"),
                _("Duplicates the smart object with its own contents file so edits do not affect the original."),
                name,
            )
        elif name == MAKE_UNIQUE_PROC:
            procedure.set_sensitivity_mask(Gimp.ProcedureSensitivityMask.DRAWABLE)
            procedure.set_menu_label(_("Make _Unique"))
            procedure.set_documentation(
                _("Make the selected smart object its own independent file"),
                _("Copies the source file to a new path and re-points the layer, breaking sharing with other layers."),
                name,
            )
        elif name == UNPACK_PROC:
            procedure.set_sensitivity_mask(Gimp.ProcedureSensitivityMask.DRAWABLE)
            procedure.set_menu_label(_("Convert to _Layers (Unpack)"))
            procedure.set_documentation(
                _("Unpack smart object contents back into regular layers"),
                _("Replaces the smart object with a layer group containing its internal layers."),
                name,
            )
        elif name == SYNC_PROC:
            procedure.set_sensitivity_mask(Gimp.ProcedureSensitivityMask.ALWAYS)
            procedure.set_menu_label(_("_Save & Sync Smart Objects"))
            procedure.set_documentation(
                _("Save the image and sync smart object parasites"),
                _("Forces an update of the portable-copy parasites from disk files, then saves the image."),
                name,
            )
        elif name == INFO_PROC:
            procedure.set_sensitivity_mask(Gimp.ProcedureSensitivityMask.ALWAYS)
            procedure.set_menu_label(_("Smart Object _Info"))
            procedure.set_documentation(
                _("Show status of all Smart Objects in this image"),
                _("Lists all smart objects with their mode (Linked/Embedded) and file status."),
                name,
            )
        elif name == CLEANUP_PROC:
            procedure.set_sensitivity_mask(Gimp.ProcedureSensitivityMask.ALWAYS)
            procedure.set_menu_label(_("Clean_up Unused Files"))
            procedure.set_documentation(
                _("Move unused smart object files to Trash"),
                _("Moves orphaned files in the smart objects folder not referenced by any open image to Trash."),
                name,
            )
        elif name == RESTORE_PROC:
            procedure.set_documentation(
                _("Restore smart object contents from the embedded parasite"),
                _("Writes each smart object's parasite back to its file on disk."),
                name,
            )
        elif name == EXPORT_PROC:
            procedure.set_sensitivity_mask(Gimp.ProcedureSensitivityMask.DRAWABLE)
            procedure.set_menu_label(_("E_xport Contents..."))
            procedure.set_documentation(
                _("Export the selected smart object's contents to a file"),
                _("Saves a copy of the smart object's internal XCF or image file to a chosen location."),
                name,
            )
            procedure.add_file_argument(
                "file",
                _("_Save As"),
                _("Destination file"),
                Gimp.FileChooserAction.SAVE,
                False,
                None,
                GObject.ParamFlags.READWRITE,
            )
        elif name == RELINK_PROC:
            procedure.set_sensitivity_mask(Gimp.ProcedureSensitivityMask.DRAWABLE)
            procedure.set_menu_label(_("Re_link to File..."))
            procedure.set_documentation(
                _("Relink the selected smart object to another file"),
                _("Points the selected link layer at another image file, keeping its mode."),
                name,
            )
            procedure.add_file_argument(
                "file",
                _("_File"),
                _("Image file to show"),
                Gimp.FileChooserAction.OPEN,
                False,
                None,
                GObject.ParamFlags.READWRITE,
            )
        elif name == REPLACE_PROC:
            procedure.set_sensitivity_mask(Gimp.ProcedureSensitivityMask.DRAWABLE)
            procedure.set_menu_label(_("_Replace Contents..."))
            procedure.set_documentation(
                _("Show another file in the selected smart object"),
                _("Points the selected link layer at another image file."),
                name,
            )
            procedure.add_file_argument(
                "file",
                _("_File"),
                _("Image file to show"),
                Gimp.FileChooserAction.OPEN,
                False,
                None,
                GObject.ParamFlags.READWRITE,
            )

        if name != RESTORE_PROC:
            procedure.add_menu_path(MENU)
            procedure.add_menu_path(LAYERS_MENU)
        return procedure


Gimp.main(SmartObjects.__gtype__, sys.argv)
