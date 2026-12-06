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
#   Layer > Smart Object > Filter Mask > Add / Sync / Remove Filter Mask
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
import random
import struct
import uuid

import gi

gi.require_version("Gimp", "3.0")
from gi.repository import Gimp
try:
    gi.require_version("Gegl", "0.4")
    from gi.repository import Gegl
except (ValueError, ImportError):
    Gegl = None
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
    if exc.__class__.__name__ == "MaskGone":
        return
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



# =========================================================================== #
# Smart Filter Mask (merged from the smart-filter-mask plug-in)
#
# A Photoshop-style filter mask shared by every non-destructive filter that sits
# between the GEGL ops hexsian:smart-fx-begin and hexsian:smart-fx-end (see
# gegl-ops/). The mask is the layer's own layer mask, kept disabled; the watcher
# below writes it to a raw .hxm file whenever it changes and End reads that file.
# White = filtered, black = original.
# =========================================================================== #

class MaskGone(Exception):
    """The mask was removed from the image (Ctrl+Z) while we were about to read it."""


BEGIN_OP = "hexsian:smart-fx-begin"
END_OP = "hexsian:smart-fx-end"

FM_ADD_PROC = "smart-filter-mask-add"
FM_SYNC_PROC = "smart-filter-mask-sync"
FM_REMOVE_PROC = "smart-filter-mask-remove"
FM_WATCHER_PROC = "smart-filter-mask-watcher"

FM_MENU = "<Image>/Layer/Smart Object/Filter Mask"
FM_LAYERS_MENU = "<Layers>/Layers Menu/Smart Object/Filter Mask"

FM_PARASITE = "gimp-smart-filter-mask"

MASK_EXT = ".hxm"
MASK_MAGIC = b"HXM3"
MASK_HEADER = struct.Struct("<4s9I")    # magic, stored w, h, layer w, h, generation, dirty x, y, w, h (little-endian)
MAX_TRACK_PIXELS = 120_000_000   # above this the mask is not kept in RAM for diffs/windows (no live mode)
FM_DEBUG = os.environ.get("SMART_FILTER_MASK_DEBUG") is not None
CACHE_MAX_AGE_S = 30 * 24 * 3600        # unused mask files older than this are pruned

# default: End is moved back on top only when you select the mask or run Sync.
# SMART_FILTER_MASK_AUTO_ORDER=always also checks every 2 s (closes open filter dialogs)
REORDER_UNDO = os.environ.get("SMART_FILTER_MASK_REORDER_UNDO", "") == "1"
AUTO_ORDER_ALWAYS = os.environ.get("SMART_FILTER_MASK_AUTO_ORDER", "") == "always"

BAND_BYTES = 4_000_000   # while painting, one band of rows of about this size is checked every tick
FULL_VERIFY_S = 1.5      # while painting, read the whole mask this often to catch changes outside the window
# Measured on 3.2.8 (33 MP): right after a write, while GIMP is rendering, a whole-mask read took
# 140-430 ms and a 1.4 MP window 165 ms; on an idle GIMP the whole mask takes 55-60 ms. Window
# reads (tile-aligned) are ON; SMART_FILTER_MASK_WINDOW=0 turns them off.
USE_WINDOW = os.environ.get("SMART_FILTER_MASK_WINDOW", "1") != "0"
READ_BUDGET_S = 0.04      # a window/band read should take about this long: its size follows the measured cost
MIN_MARGIN = 128          # smallest margin around the last change (one tile column)
IDLE_BAND_S = 0.06        # at rest the mask is checked band by band this often (a whole-mask read costs
                          # 100-150 ms of GIMP's main thread, 2.5 times a second, even when nothing happens)
IDLE_FULL_S = 10.0        # ... and read whole this often as a safety net
FAST_TICK_MS = 25         # watcher period while a layer mask is being edited
LIVE_SYNC = os.environ.get("SMART_FILTER_MASK_LIVE", "1") != "0"   # 0 = wait until the stroke ends
TICK_MS = 400            # watcher period
RESCAN_S = 2.0           # how often to look for new/removed masked layers
FALLBACK_READ_S = 2.0    # mask read period when we cannot tell if the mask is active
REFRESH_DELAY_MS = 400   # second layer.update() (verified: the first alone can lag)


# --------------------------------------------------------------------------- #
# Pure helpers (unit-tested without GIMP)
# --------------------------------------------------------------------------- #

HEARTBEAT_NAME = "watcher.alive"     # touched by the watcher about once a second; the guard plug-in reads it


def heartbeat_path():
    return os.path.join(cache_dir(), HEARTBEAT_NAME)


def touch_heartbeat():
    try:
        os.makedirs(cache_dir(), exist_ok=True)
        with open(heartbeat_path(), "a"):
            pass
        os.utime(heartbeat_path(), None)
    except OSError:
        pass


def cache_dir():
    return os.path.join(GLib.get_user_cache_dir(), "gimp-smart-filter-mask")


def new_tag():
    """Unique per masked layer; stored in Begin, End and the layer parasite."""
    return uuid.uuid4().hex[:12]


def mask_path_for(tag, folder=None):
    return os.path.join(folder or cache_dir(), "%s%s" % (tag, MASK_EXT))


def end_needs_move(ops):
    """ops: operation names in the order Layer.get_filters() returns them.

    Begin is always created first (below), End second (above). The list order is
    not documented (UNVERIFIED), so deduce the direction from where Begin sits:
    if Begin comes before End the list runs bottom -> top, so End must be last;
    otherwise it runs top -> bottom, so End must be first.
    Returns None when the pair is incomplete, else True/False."""
    try:
        b = ops.index(BEGIN_OP)
        e = ops.index(END_OP)
    except ValueError:
        return None
    return e != (len(ops) - 1 if b < e else 0)


class Debounce:
    """Turn a stream of signatures into 'sync now' decisions.

    Sync only once the signature has been the same for two consecutive ticks
    (the stroke is finished), and only if it differs from what was last synced.
    A brand-new tracker (synced=None) syncs once on first sight, which also
    regenerates a missing cache file after reopening an XCF."""

    def __init__(self):
        self.last = None
        self.synced = None

    def feed(self, sig, immediate=False):
        """immediate=True: sync on the first changed signature (live feedback while
        painting or erasing) instead of waiting for it to settle."""
        if immediate and sig != self.synced:
            self.last = self.synced = sig
            return True
        if sig == self.synced:
            self.last = sig
            return False
        if sig != self.last:
            self.last = sig
            return False
        self.synced = sig
        return True

    def mark_synced(self, sig):
        self.last = sig
        self.synced = sig


def should_read_mask(forced, mask_active, now, last_read):
    """Reading a whole mask is not free: do it when forced (new layer, size
    change), when the mask is the active component, or - if we cannot tell
    (mask_active is None) - at most every FALLBACK_READ_S seconds."""
    if forced or mask_active:
        return True
    if mask_active is None:
        return (now - last_read) >= FALLBACK_READ_S
    return False


def mask_signature(w, h, data):
    return (w, h, zlib.crc32(data))


def next_read_delay(elapsed, factor=0.5):
    """Pause after a read, proportional to how long it took, so a slow whole-mask read never
    piles up. Window reads use factor 0: they are cheap, and when one is slow it is because
    GIMP is busy painting, which waiting longer does not help (measured: a 3x back-off after
    a 230 ms read made updates arrive 300-800 ms apart)."""
    return max(0.0, factor * elapsed)


def mask_header(w, h, gen=0, dirty=None):
    """The 40-byte header of a mask file: magic, width, height, layer width, layer height
    (the mask always has the layer's size), generation, dirty rectangle x, y, w, h
    (uint32 little-endian). dirty = what changed since generation - 1; None or zero size
    = unknown, treat as everything. The pixels follow: w*h bytes, row by row, top to
    bottom. Raw on purpose: no PNG codec, no colour management, and the op reads it
    through GIO so non-ASCII paths work on every OS."""
    dx, dy, dw, dh = dirty if dirty else (0, 0, 0, 0)
    return MASK_HEADER.pack(MASK_MAGIC, w, h, w, h, gen & 0xFFFFFFFF, dx, dy, dw, dh)


def file_generation(path):
    """Generation stored in a mask file, None if it cannot be read."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(MASK_HEADER.size)
        if len(head) != MASK_HEADER.size:
            return None
        fields = MASK_HEADER.unpack(head)
        return fields[5] if fields[0] == MASK_MAGIC else None
    except (OSError, struct.error):
        return None


def diff_rect(prev, new, w, h, stripe=16):
    """Exact bounding box (x, y, w, h) of the bytes that differ between two w*h 8-bit
    images, None if identical. Stripes of rows are compared with memcmp-speed slice
    equality; only differing rows are examined, with big-integer XOR to find the
    first and last differing byte (about 20 us per 10000-byte row)."""
    if prev == new:
        return None
    a, b = prev, new          # bytes slices compare with memcmp (memoryview slices do not)
    y0 = y1 = None
    x0, x1 = w, -1
    for ys in range(0, h, stripe):
        ye = min(ys + stripe, h)
        if a[ys * w:ye * w] == b[ys * w:ye * w]:
            continue
        for y in range(ys, ye):
            o = y * w
            ra, rb = a[o:o + w], b[o:o + w]
            if ra == rb:
                continue
            if y0 is None:
                y0 = y
            y1 = y
            x = int.from_bytes(ra, "big") ^ int.from_bytes(rb, "big")
            lo = w - (x.bit_length() + 7) // 8                 # first differing byte
            hi = w - 1 - ((x & -x).bit_length() - 1) // 8      # last differing byte
            if lo < x0:
                x0 = lo
            if hi > x1:
                x1 = hi
    if y0 is None:
        return None
    return (x0, y0, x1 - x0 + 1, y1 - y0 + 1)


def expand_rect(r, w, h, min_margin=512, max_margin=768, tile=(128, 64)):
    """Grow a changed rectangle: the next change of a stroke is almost always near it.
    The result is aligned to GIMP's 128x64 tile grid (a whole-tile read is the cheap one)."""
    x, y, rw, rh = r
    mx, my = max(min_margin, min(2 * rw, max_margin)), max(min_margin, min(2 * rh, max_margin))
    tx, ty = tile
    x0, y0 = max(0, (x - mx) // tx * tx), max(0, (y - my) // ty * ty)
    x1 = min(w, -(-(x + rw + mx) // tx) * tx)
    y1 = min(h, -(-(y + rh + my) // ty) * ty)
    return (x0, y0, x1 - x0, y1 - y0)


def fit_window(dirty, prev_center, w, h, cost, budget=READ_BUDGET_S):
    """Window to read next: around `dirty`, with a margin that follows how far the last
    change moved (a fast stroke needs more room), then shrunk until the read is predicted
    to fit `budget` seconds. cost = measured seconds per pixel. While GIMP is busy a read
    costs about 0.3 ms per tile, so a 4.5 MP window took 180-490 ms for a change of 0.3 MP;
    a smaller window is read sooner, the stroke moves less between two reads, and that in
    turn lets the window stay small. Also returns the centre of `dirty` for the next call."""
    cx, cy = dirty[0] + dirty[2] // 2, dirty[1] + dirty[3] // 2
    if prev_center is None:
        m = 256
    else:
        m = int(1.5 * max(abs(cx - prev_center[0]), abs(cy - prev_center[1])))
    m = max(MIN_MARGIN, min(768, m))
    limit = budget / cost if cost and cost > 0 else None
    while True:
        rect = expand_rect(dirty, w, h, min_margin=m, max_margin=m)
        if limit is None or rect[2] * rect[3] <= limit or m <= MIN_MARGIN:
            return rect, (cx, cy)
        m = max(MIN_MARGIN, m * 3 // 4)


def band_budget(cost, budget=READ_BUDGET_S):
    """Bytes of one scan band: what fits the time budget, between 0.5 MB and BAND_BYTES."""
    if not cost or cost <= 0:
        return BAND_BYTES
    return int(max(500_000, min(BAND_BYTES, budget / cost)))


def band_rect(w, h, y, budget=BAND_BYTES):
    """The next band of whole rows to check (about `budget` bytes, 64-row aligned) and
    the row where the following band starts (wraps to 0 after the last one)."""
    rows = max(64, (budget // max(1, w)) // 64 * 64)
    rows = min(rows, h)
    y = y if 0 <= y < h else 0
    rows = min(rows, h - y)
    nxt = y + rows
    return (0, y, w, rows), (nxt if nxt < h else 0)


def extract_window(data, w, rect):
    x, y, rw, rh = rect
    return b"".join(data[(y + j) * w + x:(y + j) * w + x + rw] for j in range(rh))


def patch_window(buf, w, rect, win):
    """Replace the rectangle of the bytearray buf by win, in place (no 33 MB copy)."""
    x, y, rw, rh = rect
    for j in range(rh):
        o = (y + j) * w + x
        buf[o:o + rw] = win[j * rw:(j + 1) * rw]


def write_atomic(path, payload, replace=os.replace, sleep=time.sleep, tries=8):
    """Write to a temp file in the same folder, then rename over path, so the GEGL op
    never sees a half-written file. payload is bytes or a list of bytes-like chunks
    (header + pixels are written one after the other: no concatenated copy in RAM).
    On Windows the rename fails while the op has the file open: retry briefly."""
    chunks = [payload] if isinstance(payload, (bytes, bytearray, memoryview)) else payload
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    try:
        with open(tmp, "wb") as fh:
            for chunk in chunks:
                fh.write(chunk)
        for i in range(tries):
            try:
                replace(tmp, path)
                return True
            except PermissionError:
                sleep(0.02 * (i + 1))
        return False
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def prune_cache(folder, now=None, max_age=CACHE_MAX_AGE_S):
    """Delete mask files nobody has touched for a long time (closed or deleted
    layers). A reopened XCF recreates its file on first sight, so this is safe."""
    now = time.time() if now is None else now
    removed = 0
    try:
        names = os.listdir(folder)
    except OSError:
        return 0
    for n in names:
        if not (n.endswith(MASK_EXT) or n.endswith(".png") or n.endswith(".tmp")):
            continue
        fp = os.path.join(folder, n)
        try:
            if now - os.path.getmtime(fp) > max_age:
                os.remove(fp)
                removed += 1
        except OSError:
            pass
    return removed


# --------------------------------------------------------------------------- #
# GIMP helpers
# --------------------------------------------------------------------------- #

def _op_name(f):
    """Operation name of a drawable filter. UNVERIFIED: get_operation_name();
    get_name() is the fallback (the popover label contains the op name)."""
    for getter in ("get_operation_name", "get_name"):
        fn = getattr(f, getter, None)
        if callable(fn):
            try:
                n = fn()
            except Exception:
                continue
            if n:
                return n
    return ""


def _match_op(name, op):
    return name == op or (op in name)


def op_names(layer):
    try:
        return [_op_name(f) for f in layer.get_filters()]
    except Exception:
        return []


def find_filters(layer):
    """Return (begin, end) filters of layer, either may be None."""
    begin = end = None
    try:
        for f in layer.get_filters():
            n = _op_name(f)
            if _match_op(n, BEGIN_OP):
                begin = f
            elif _match_op(n, END_OP):
                end = f
    except Exception as e:
        _log_error("find_filters", e)
    return begin, end


def has_filter_mask(layer):
    b, e = find_filters(layer)
    return b is not None and e is not None


def _read_tag(layer):
    p = layer.get_parasite(FM_PARASITE)
    if p is None:
        return None
    try:
        return json.loads(bytes(p.get_data()).decode("utf-8")).get("tag")
    except (ValueError, UnicodeDecodeError):
        return None


def _write_tag(layer, tag):
    data = json.dumps({"tag": tag, "v": 1}, separators=(",", ":")).encode("utf-8")
    return layer.attach_parasite(Gimp.Parasite.new(FM_PARASITE, _PERSISTENT, data))


def _set_config(config, props):
    """Set GEGL op properties on a filter config. 'mask-path' may expect a plain
    string or a Gio.File depending on the binding (UNVERIFIED): try both."""
    for key, value in props.items():
        try:
            config.set_property(key, value)
        except (TypeError, ValueError):
            if isinstance(value, str) and "path" in key:
                config.set_property(key, Gio.File.new_for_path(value))
            else:
                raise


class _NoUndo:
    """Keep housekeeping edits (moving End, fixing a path) out of the undo history.
    UNVERIFIED: Image.undo_freeze()/undo_thaw() exist and behave like that."""

    def __init__(self, image):
        self.image = image
        self.frozen = False

    def __enter__(self):
        try:
            self.frozen = bool(self.image.undo_freeze())
        except Exception:
            self.frozen = False
        return self

    def __exit__(self, *exc):
        if self.frozen:
            try:
                self.image.undo_thaw()
            except Exception as e:
                _log_error("undo_thaw", e)
        return False


def new_filter(layer, op, name, props):
    f = Gimp.DrawableFilter.new(layer, op, name)
    if f is None:
        raise RuntimeError(_("operation %s is not available") % op)
    _set_config(f.get_config(), props)
    f.update()
    return f


_alive_at = [0.0]
ALIVE_EVERY_S = 0.0      # the mask is checked before every chunk (0 = no throttling)
CHUNK_PX = 131072        # pixels per chunk (16 tiles): a removal is only fatal inside the chunk being fetched
CHUNK_COLS = 2048


def mask_alive(mask, force=False):
    """False when the mask is no longer part of an image. GIMP KILLS a plug-in that asks for
    tiles of a drawable that was removed from the image, and Ctrl+Z removes a layer mask:
    seen as 'tried reading from drawable N which was removed from the image (killing)',
    after which the watcher was gone for the rest of the session. A read takes up to
    0.3-0.5 s while GIMP is busy, so the check is repeated during it. UNVERIFIED: is_attached()."""
    now = time.monotonic()
    if not force and now - _alive_at[0] < ALIVE_EVERY_S:
        return True
    _alive_at[0] = now
    fn = getattr(mask, "is_attached", None) or getattr(mask, "is_valid", None)
    if not callable(fn):
        return True
    try:
        return bool(fn())
    except Exception:
        return False


def _read_grey(mask, x, y, w, h):
    """Pixels of a rectangle as 8-bit grey, read in chunks of about CHUNK_PX pixels (whole
    tile rows, at most CHUNK_COLS wide) with mask_alive() before each chunk: the removal of
    the mask by Ctrl+Z / a jump in the Undo History is only fatal while a chunk is fetched."""
    if not mask_alive(mask, force=True):
        raise MaskGone()
    buf = mask.get_buffer()
    cols = min(w, CHUNK_COLS)
    rows = max(64, CHUNK_PX // max(1, cols) // 64 * 64)

    def fetch(cx, cy, cw, ch):
        d = buf.get(Gegl.Rectangle.new(cx, cy, cw, ch), 1.0, "Y u8", Gegl.AbyssPolicy.NONE)
        return d if isinstance(d, bytes) else bytes(d)

    if cols == w:
        parts = []
        yy = y
        while yy < y + h:
            if not mask_alive(mask):
                raise MaskGone()
            ch = min(rows, y + h - yy)
            parts.append(fetch(x, yy, w, ch))
            yy += ch
        return parts[0] if len(parts) == 1 else b"".join(parts)
    out = bytearray(w * h)
    yy = y
    while yy < y + h:
        ch = min(rows, y + h - yy)
        xx = x
        while xx < x + w:
            if not mask_alive(mask):
                raise MaskGone()
            cw = min(cols, x + w - xx)
            d = fetch(xx, yy, cw, ch)
            for r in range(ch):
                o = (yy - y + r) * w + (xx - x)
                out[o:o + cw] = d[r * cw:(r + 1) * cw]
            xx += cw
        yy += ch
    return bytes(out)


def read_mask_data(mask):
    """(width, height, bytes) of the layer mask as 8-bit grey, in the mask's own
    values (what Show Layer Mask displays). One read feeds both the change
    detector and the export. UNVERIFIED: Gegl.Buffer.get returns bytes."""
    _ensure_gegl()
    t0 = time.monotonic()
    w, h = mask.get_width(), mask.get_height()
    data = _read_grey(mask, 0, 0, w, h)
    if FM_DEBUG:
        sys.stderr.write("[smart-filter-mask] read %dx%d: %.0f ms\n" % (w, h, (time.monotonic() - t0) * 1000))
    return w, h, data


_written = {}      # path -> (generation, w, h, dirty) of the last file THIS process wrote


def last_dirty(path):
    rec = _written.get(path)
    return rec[3] if rec else None


def export_mask(layer, path, data=None, dirty=None):
    """Write the layer mask to path (see mask_header). The mask always starts at the
    layer's own (0,0), whatever the layer offset or rotation. data = the result of
    read_mask_data when the caller already has it. dirty = rectangle that changed since
    the file this process wrote before (None = unknown: End redraws everything).
    The first write of a process, and every write from the menu command (a different
    process), gets a random generation, so End can never mistake it for the next one."""
    mask = layer.get_mask()
    if mask is None:
        return False
    w, h, raw = data if data is not None else read_mask_data(mask)
    prev = _written.get(path)
    if dirty is not None and not (prev and prev[1:3] == (w, h)):
        dirty = None
    gen = ((prev[0] + 1) & 0xFFFFFFFF) or 1 if prev else (random.getrandbits(31) | 1)
    t0 = time.monotonic()
    ok = write_atomic(path, [mask_header(w, h, gen, dirty), raw])
    if ok:
        _written[path] = (gen, w, h, dirty)
    else:
        _written.pop(path, None)
    if FM_DEBUG:
        sys.stderr.write("[smart-filter-mask] [%.3f] wrote gen %d %dx%d (%s): %.0f ms\n" % (time.monotonic(), gen, w, h, dirty, (time.monotonic() - t0) * 1000))
    return ok


def read_mask_window(mask, rect):
    """Bytes of just a rectangle of the mask (same values as read_mask_data)."""
    _ensure_gegl()
    x, y, rw, rh = rect
    t0 = time.monotonic()
    data = _read_grey(mask, x, y, rw, rh)
    if len(data) != rw * rh:
        raise ValueError("window read gave %d bytes, expected %d" % (len(data), rw * rh))
    if FM_DEBUG:
        sys.stderr.write("[smart-filter-mask] window read %s: %.0f ms\n" % (rect, (time.monotonic() - t0) * 1000))
    return data


_late = {}       # layer id -> [timer id, union rect or None (= whole layer)]


def _union(a, b):
    if a is None or b is None:
        return None
    x0, y0 = min(a[0], b[0]), min(a[1], b[1])
    x1, y1 = max(a[0] + a[2], b[0] + b[2]), max(a[1] + a[3], b[1] + b[3])
    return (x0, y0, x1 - x0, y1 - y0)


def refresh_layer(layer, rect=None):
    """Verified: layer.update() makes GIMP redraw once the End op has been invalidated by
    its file monitor. A second update follows after a short delay, but only ONCE per quiet
    period: while you paint it is pushed back by every change (measured: with a second
    update after every change, GIMP rendered the area three times per change - the update,
    End's trailing invalidate and this one - and a read of the mask then waited 300-390 ms).
    rect = (x, y, w, h) limits the redraw to what changed (UNVERIFIED for partial)."""
    if rect is not None and not (rect[2] > 0 and rect[3] > 0):
        rect = None

    def _upd(r):
        try:
            if r:
                layer.update(*r)
            else:
                layer.update(0, 0, layer.get_width(), layer.get_height())
            Gimp.displays_flush()
        except Exception as e:
            _log_error("refresh_layer", e)

    _upd(rect)
    try:
        lid = layer.get_id()
    except Exception:
        lid = id(layer)
    pending = _late.get(lid)
    union = rect
    if pending:
        union = _union(pending[1], rect)
        try:
            GLib.source_remove(pending[0])
        except Exception:
            pass

    def _late_update():
        _late.pop(lid, None)
        _upd(union)
        return False

    _late[lid] = [GLib.timeout_add(REFRESH_DELAY_MS, _late_update), union]


def mask_is_active(image, mask):
    """True/False if the layer mask is the selected drawable, None if unknown.
    UNVERIFIED: get_selected_drawables() contains the mask when it is the active
    component."""
    try:
        ids = [d.get_id() for d in image.get_selected_drawables()]
    except Exception:
        return None
    if not ids:
        return None
    return mask.get_id() in ids


_gegl_ready = [False]


def _ensure_gegl():
    """The plug-in process does not initialise GEGL (seen: has_operation asserts).
    Reading pixels through Gegl.Buffer may need it. UNVERIFIED: Gegl.init(None)."""
    if _gegl_ready[0]:
        return
    _gegl_ready[0] = True
    try:
        Gegl.init(None)
    except Exception as e:
        _log_error("Gegl.init", e)


def read_mask_signature(layer, mask, with_sig=True):
    """Returns (signature, data) or (None, None). data goes to sync_layer so the
    mask is read from GIMP only once per change. with_sig=False skips the crc32
    (about 15 ms for 33 MP) and returns True in its place."""
    try:
        data = read_mask_data(mask)
        return (mask_signature(*data) if with_sig else True), data
    except Exception as e:
        _log_error("read_mask_signature", e)
        return None, None


def ensure_end_last(layer):
    """Keep End above every other filter (so filters added later are masked).
    GIMP appends new filters on top, i.e. after End. UNVERIFIED: no reorder API is
    known to us, so End is recreated (same tag/path/amount/blend/opacity) and
    appended again, after deleting the old one with DrawableFilter.delete().
    Returns True if something was moved."""
    names = op_names(layer)
    if not end_needs_move(names):
        return False
    _begin, end = find_filters(layer)
    if end is None:
        return False
    cfg = end.get_config()
    props = {}
    for key in ("tag", "mask-path", "amount"):
        try:
            props[key] = cfg.get_property(key)
        except Exception:
            pass
    keep = {}
    for getter in ("get_opacity", "get_blend_mode", "get_visible"):
        fn = getattr(end, getter, None)
        if callable(fn):
            try:
                keep[getter[4:]] = fn()
            except Exception:
                pass
    name = end.get_name() if hasattr(end, "get_name") else _("Smart Filter Mask")
    # Default: silent (undo frozen). Pushing an undo step here would wipe the REDO history:
    # End is moved right when the mask gets selected, which is exactly what happens while you
    # walk back and forth in the undo history. The undo history still names the old End, so
    # after Ctrl+Z to the base a leftover End is removed by cleanup_orphan_end().
    # SMART_FILTER_MASK_REORDER_UNDO=1 records the move as one undo step instead.
    image = layer.get_image()
    if not REORDER_UNDO:
        with _NoUndo(image):
            return _recreate_end(layer, end, name, props, keep)
    image.undo_group_start()
    try:
        return _recreate_end(layer, end, name, props, keep)
    finally:
        image.undo_group_end()


def cleanup_orphan_end(layer):
    """After Ctrl+Z to the base, the End that was moved silently is still on the layer while
    Begin and the mask are gone (the tag parasite may stay: GIMP reported "Can't undo Attach
    Parasite"). An End without Begin does nothing useful and add_filter_mask always appends Begin
    first: delete it (silently), so redo can put the original filters back."""
    begin, end = find_filters(layer)
    if end is None or begin is not None:
        return False
    try:
        with _NoUndo(layer.get_image()):
            end.delete()
    except Exception as e:
        _log_error("cleanup orphan End", e)
        return False
    if FM_DEBUG:
        sys.stderr.write("[smart-filter-mask] removed a leftover End after undo\n")
    return True


def _recreate_end(layer, end, name, props, keep):
    new = new_filter(layer, END_OP, name, props)
    for key, setter in (("opacity", "set_opacity"), ("blend_mode", "set_blend_mode"), ("visible", "set_visible")):
        fn = getattr(new, setter, None)
        if key in keep and callable(fn):
            try:
                fn(keep[key])
            except Exception:
                pass
    end.delete()
    layer.append_filter(new)
    return True


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #

def add_filter_mask(procedure, image, layer):
    if isinstance(layer, Gimp.GroupLayer):
        return error(procedure, _("Filter masks are not supported on layer groups."))
    if has_filter_mask(layer):
        return error(procedure, _("This layer already has a filter mask."))

    tag = new_tag()
    path = mask_path_for(tag)
    # Ask GIMP's core to create the filters BEFORE changing anything: this is the
    # real test that the two GEGL ops are installed. (Gegl.has_operation() is not
    # usable here: GEGL is not initialised inside a plug-in process.)
    try:
        begin = new_filter(layer, BEGIN_OP, _("Smart Filter Begin"), {"tag": tag})
        end = new_filter(layer, END_OP, _("Smart Filter Mask"),
                         {"tag": tag, "mask-path": path, "amount": 1.0})
    except Exception as e:
        _log_error("create filters", e)
        return error(procedure, _(
            "GIMP could not create the Smart FX filters (%s). Make sure smart-fx-begin.so and "
            "smart-fx-end.so are in GIMP's GEGL plug-in folder and restart GIMP.") % e)

    image.undo_group_start()
    try:
        mask = layer.get_mask()
        if mask is None:
            mask = layer.create_mask(Gimp.AddMaskType.WHITE)
            layer.add_mask(mask)
        layer.set_apply_mask(False)       # the mask is only a paint surface
        if not export_mask(layer, path):  # the file must exist before End reads it
            return error(procedure, _("Could not write the mask file %s") % path)
        layer.append_filter(begin)
        layer.append_filter(end)
    finally:
        image.undo_group_end()
    # The tag is bookkeeping, not an edit: recorded outside the undo history it cannot
    # trigger GIMP's "Can't undo Attach Parasite to Item" warning when Add Filter Mask is
    # undone. A tag left on the layer after Ctrl+Z is harmless: filters decide, see
    # has_filter_mask(), and the next Add Filter Mask overwrites it.
    with _NoUndo(image):
        _write_tag(layer, tag)
    refresh_layer(layer)
    Gimp.displays_flush()
    return success(procedure)


def sync_filter_mask(procedure, image, layer=None):
    layers = [layer] if layer is not None else list(_iter_all_layers(image.get_layers()))
    n = 0
    for lyr in layers:
        if not has_filter_mask(lyr):
            continue
        try:
            ensure_end_last(lyr)
            if sync_layer(lyr):
                n += 1
        except Exception as e:
            _log_error("sync_filter_mask", e)
    if layer is not None and n == 0:
        return error(procedure, _("This layer has no filter mask."))
    return success(procedure)


def sync_layer(layer, data=None, dirty=None):
    """Export the mask and make GIMP redraw. Returns True on success.
    The file name comes from the layer's tag, so an XCF opened on another machine
    (or after the cache was cleaned) is repaired: End's mask-path is rewritten."""
    begin, end = find_filters(layer)
    if end is None:
        return False
    tag = _read_tag(layer)
    cfg = end.get_config()
    try:
        configured = cfg.get_property("mask-path")
    except Exception:
        configured = None
    if hasattr(configured, "get_path"):
        configured = configured.get_path()
    path = mask_path_for(tag) if tag else configured
    if not path:
        return False
    ok = export_mask(layer, path, data, dirty)
    if ok and configured != path:
        try:
            with _NoUndo(layer.get_image()):
                _set_config(cfg, {"mask-path": path})
                end.update()
        except Exception as e:
            _log_error("repair mask-path", e)
    if ok:
        refresh_layer(layer, last_dirty(path))
    return ok


def remove_filter_mask(procedure, image, layer):
    begin, end = find_filters(layer)
    if begin is None and end is None:
        return error(procedure, _("This layer has no filter mask."))
    path = None
    if end is not None:
        try:
            path = end.get_config().get_property("mask-path")
            if hasattr(path, "get_path"):
                path = path.get_path()
        except Exception:
            path = None
    image.undo_group_start()
    try:
        for f in (begin, end):
            if f is not None:
                f.delete()               # UNVERIFIED method name
        if layer.get_mask() is not None:
            layer.remove_mask(Gimp.MaskApplyMode.DISCARD)
        try:
            layer.detach_parasite(FM_PARASITE)
        except Exception:
            pass
    finally:
        image.undo_group_end()
    if path:
        _written.pop(path, None)
        try:
            os.remove(path)
        except OSError:
            pass
    Gimp.displays_flush()
    return success(procedure)


# --------------------------------------------------------------------------- #
# Background watcher
# --------------------------------------------------------------------------- #

class LayerState:
    def __init__(self, path=None):
        self.path = path
        self.debounce = Debounce()    # only used when LIVE_SYNC is off or the mask is huge
        self.geom = None
        self.forced = True            # first sight: read + sync once (restores the cache file)
        self.last = None              # (w, h, bytes|bytearray): the mask as of our last read
        self.win = None               # rectangle around the last change: all that is read while painting
        self.last_full = 0.0
        self.win_until = 0.0          # painting mode lasts until this time (renewed by every change)
        self.idle = 0                 # consecutive ticks without a change (polling slows down)
        self.scan_y = 0               # next row band to check for changes outside the window
        self.cost = 1e-8              # measured seconds per pixel of a window/band read (moving average)
        self.center = None            # centre of the last change (how fast the stroke moves)
        self.last_read = 0.0
        self.next_read = 0.0          # adaptive back-off for big masks
        self.was_active = False
        self.misordered = 0           # consecutive rescans in which End was not on top
        self.verify = False           # one more look at the mask, as a normal diff (after leaving the mask)
        self.fresh = True             # first sight of the layer (new layer, or back from an Undo History jump)


def _reorder(layer, reorder_ok):
    """Move End back on top. Never run while a filter dialog may be open: GIMP shows
    the dialog's preview as a filter on top of the stack, which looks exactly like
    a misplaced End, and changing the stack closes the dialog."""
    try:
        if ensure_end_last(layer):
            refresh_layer(layer)
    except Exception as e:
        reorder_ok[0] = False
        _log_error("auto order disabled", e)


def _sync(lyr, st, data, dirty):
    try:
        sync_layer(lyr, data, dirty)
    except Exception as e:
        _log_error("watcher sync", e)


def _check_region(st, mask, geom, rect):
    """Read one rectangle of the mask and compare it with what we last saw. Returns the
    changed part as a rectangle in mask coordinates, None if nothing changed, and the
    bytes read."""
    t0 = time.monotonic()
    wb = read_mask_window(mask, rect)
    x, y, rw, rh = rect
    if rw * rh >= 100_000:
        st.cost = max(1e-9, 0.6 * st.cost + 0.4 * (time.monotonic() - t0) / (rw * rh))
    local = diff_rect(extract_window(st.last[2], geom[0], rect), wb, rw, rh)
    if local is None:
        return None, wb
    return (x + local[0], y + local[1], local[2], local[3]), wb


def _apply_change(st, lyr, geom, rect, wb, dirty, now):
    if not isinstance(st.last[2], bytearray):
        st.last = (geom[0], geom[1], bytearray(st.last[2]))     # once; then edited in place
    patch_window(st.last[2], geom[0], rect, wb)
    st.win, st.center = fit_window(dirty, st.center, geom[0], geom[1], st.cost)
    st.win_until = now + FULL_VERIFY_S
    st.idle = 0
    _sync(lyr, st, st.last, dirty)


def _watch_window(st, lyr, mask, geom, now):
    """Painting: read only the (tile-aligned) rectangle around the last change, and when
    nothing changed there, one band of rows (round robin) so a stroke that jumped out of
    the window is still found within a fraction of a second, without ever reading the
    whole mask in one go (a 33 MB read is the one that stalls for 200-700 ms while GIMP
    paints). Returns True when the tick is handled, False to fall back to a full read."""
    try:
        dirty, wb = _check_region(st, mask, geom, st.win)
        if dirty is not None:
            _apply_change(st, lyr, geom, st.win, wb, dirty, now)
            st.next_read = now
            return True
        band, st.scan_y = band_rect(geom[0], geom[1], st.scan_y, band_budget(st.cost))
        dirty, wb = _check_region(st, mask, geom, band)
        if dirty is not None:
            _apply_change(st, lyr, geom, band, wb, dirty, now)
            st.next_read = now
            return True
    except Exception as e:
        _log_error("window read", e)
        st.win = None
        return False
    st.idle += 1                       # quiet: poll less and less often (up to 120 ms apart)
    st.next_read = now + min(0.12, 0.02 * st.idle)
    return True


def _watch_idle(st, lyr, mask, geom, now):
    """At rest (no change for a while): one band of rows per tick, round robin, instead of
    reading the whole mask. A stroke is found within one sweep (about half a second) and the
    painting mode (windows around the change) takes over from there."""
    try:
        band, st.scan_y = band_rect(geom[0], geom[1], st.scan_y, band_budget(st.cost))
        dirty, wb = _check_region(st, mask, geom, band)
        if dirty is not None:
            _apply_change(st, lyr, geom, band, wb, dirty, now)
            st.next_read = now
            return True
    except Exception as e:
        _log_error("idle band read", e)
        st.win = None
        return False
    st.idle += 1
    st.next_read = now + IDLE_BAND_S
    return True


def _watch_full(st, lyr, mask, geom, now):
    # somebody else (the Sync command, another GIMP) wrote the file since we did: our
    # picture of what End shows is wrong, so forget it and send everything
    if st.path and st.last is not None:
        gen = file_generation(st.path)
        rec = _written.get(st.path)
        if gen is not None and rec and gen != rec[0]:
            st.last, st.win = None, None
    sig, data = read_mask_signature(lyr, mask, with_sig=False)
    st.next_read = now + next_read_delay(time.monotonic() - now)
    if sig is None:
        return
    track = geom[0] * geom[1] <= MAX_TRACK_PIXELS
    live = LIVE_SYNC and track
    if st.last and st.last[:2] == data[:2] and st.last[2] == data[2] and not st.forced:
        st.last_full = now
        st.win, st.win_until = None, 0.0
        st.idle += 1                # nothing is happening: whole-mask polling at most every 0.4 s
        st.next_read = max(st.next_read, now + min(0.4, 0.05 * st.idle))
        return                      # unchanged (a byte compare is cheaper than a crc)
    old = st.last
    st.idle = 0
    st.last, st.last_full = (data if track else None), now
    dirty = None
    if old and old[:2] == data[:2] and not st.forced:
        dirty = diff_rect(old[2], data[2], data[0], data[1])
    if dirty and USE_WINDOW and live:
        st.win, st.center = fit_window(dirty, st.center, data[0], data[1], st.cost)
    else:
        st.win = None
    st.win_until = now + FULL_VERIFY_S
    # live mode: any change syncs at once, so a unique value stands in for the crc
    sig = ("live", now) if live else mask_signature(*data)
    if st.debounce.feed(sig, immediate=live):
        st.forced = False
        _sync(lyr, st, data, dirty)


def watch_layer(st, img, lyr, now, reorder_ok):
    mask = lyr.get_mask()
    if mask is None:
        return
    geom = (lyr.get_width(), lyr.get_height())
    if st.geom != geom:
        st.geom = geom
        st.forced = True
        st.last = st.win = None
    if st.fresh:
        st.fresh = False
        # First sight: a new layer, or one that came back through the Undo History. Redo
        # restores the filters in their ORIGINAL order, with the filters added later after
        # End, where the mask does not reach them: put End on top before anything is painted.
        if reorder_ok[0]:
            _reorder(lyr, reorder_ok)
    active = mask_is_active(img, mask)
    if st.was_active and active is False:
        # last look right after leaving the mask. A plain diff: when nothing changed it is
        # not even written (a forced read wrote the whole mask and made GIMP redraw everything:
        # 2-7 s of stalls on a 33 MP image every time the selection moved off the mask)
        st.verify = True
    if active and not st.was_active and reorder_ok[0]:
        # selecting the mask already closes any filter dialog, so this is the one
        # moment when moving End cannot disturb the user
        _reorder(lyr, reorder_ok)
    st.was_active = bool(active)
    look = st.forced or st.verify
    if not should_read_mask(look, active, now, st.last_read):
        return
    if now < st.next_read and not look:
        return
    st.last_read = now
    verify, st.verify = st.verify, False
    if USE_WINDOW and LIVE_SYNC and not look and st.last and st.last[:2] == geom:
        if st.win and now < st.win_until:
            if _watch_window(st, lyr, mask, geom, now):
                return
        elif now - st.last_full < IDLE_FULL_S:
            if _watch_idle(st, lyr, mask, geom, now):
                return
    if FM_DEBUG:
        why = "forced" if st.forced else "verify after leaving the mask" if verify else (
            "no previous picture" if not st.last else "size changed" if st.last[:2] != geom else
            "periodic check" if not st.win else "window expired")
        sys.stderr.write("[smart-filter-mask] whole-mask read: %s\n" % why)
    _watch_full(st, lyr, mask, geom, now)


def start_filter_mask_watcher():
    """Persistent extension. Every tick, for each layer that has a filter mask, notice
    that the mask was painted / the layer was resized and export it. End is moved back
    on top when you select the mask (never in the background: see _reorder)."""
    try:
        prune_cache(cache_dir())
    except Exception as e:
        _log_error("prune_cache", e)

    states = {}            # layer id -> LayerState
    tracked = {}           # layer id -> (image, layer)
    last_scan = [0.0]
    last_beat = [0.0]
    reorder_ok = [os.environ.get("SMART_FILTER_MASK_AUTO_ORDER", "1") != "0"]

    def rescan():
        found = {}
        for img in Gimp.get_images():
            for lyr in _iter_all_layers(img.get_layers()):
                b, e = find_filters(lyr)
                if b is not None and e is not None:
                    found[lyr.get_id()] = (img, lyr)
                elif e is not None and b is None:
                    cleanup_orphan_end(lyr)
        if FM_DEBUG:
            for lid in found:
                if lid not in tracked:
                    sys.stderr.write("[smart-filter-mask] tracking layer %s\n" % lid)
            for lid in tracked:
                if lid not in found:
                    sys.stderr.write("[smart-filter-mask] layer %s has no filter mask any more\n" % lid)
        for lid in list(tracked):
            if lid not in found:        # layer closed / mask removed: free its RAM
                tracked.pop(lid, None)
                st = states.pop(lid, None)
                if st and st.path:
                    _written.pop(st.path, None)
        for lid, pair in found.items():
            tracked[lid] = pair
            st = states.setdefault(lid, LayerState())
            tag = _read_tag(pair[1])
            st.path = mask_path_for(tag) if tag else st.path

    def tick():
        try:
            now = time.monotonic()
            if now - last_beat[0] >= 1.0:
                last_beat[0] = now
                touch_heartbeat()
            if now - last_scan[0] >= RESCAN_S:
                last_scan[0] = now
                rescan()
                if reorder_ok[0] and AUTO_ORDER_ALWAYS:
                    for lid, (img, lyr) in list(tracked.items()):
                        st = states[lid]
                        st.misordered = st.misordered + 1 if end_needs_move(op_names(lyr)) else 0
                        if st.misordered < 2:
                            continue
                        st.misordered = 0
                        _reorder(lyr, reorder_ok)
            for lid, (img, lyr) in list(tracked.items()):
                try:
                    watch_layer(states[lid], img, lyr, now, reorder_ok)
                except Exception as e:
                    _log_error("watch layer", e)
        except Exception as e:
            _log_error("watcher tick", e)
        GLib.timeout_add(FAST_TICK_MS if any(st.was_active for st in states.values()) else TICK_MS, tick)
        return False

    GLib.timeout_add(TICK_MS, tick)


# --------------------------------------------------------------------------- #
# Registration
# --------------------------------------------------------------------------- #



FM_PROCS = (FM_ADD_PROC, FM_SYNC_PROC, FM_REMOVE_PROC)


def run_watcher(procedure, config, data):
    """Persistent background extension:
    1. Auto-restores smart object contents when a new image is opened.
    2. Watches smart object disk files and syncs changes into RAM parasites
       (both modes — the parasite is the portable copy)."""
    procedure.persistent_ready()
    procedure.get_plug_in().persistent_enable()

    try:
        start_filter_mask_watcher()
    except Exception as e:
        _log_error("filter mask watcher", e)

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
        if name in FM_PROCS:
            layer = drawables[0] if drawables else None
            if name == FM_ADD_PROC:
                return add_filter_mask(procedure, image, layer)
            if name == FM_REMOVE_PROC:
                return remove_filter_mask(procedure, image, layer)
            return sync_filter_mask(procedure, image, layer)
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
        ] + list(FM_PROCS)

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

        if name in FM_PROCS:
            procedure = Gimp.ImageProcedure.new(self, name, Gimp.PDBProcType.PLUGIN, run, None)
            procedure.set_image_types("*")
            procedure.set_attribution("GIMPhoto", "GIMPhoto and gimp-setup contributors", "2026")
            procedure.set_sensitivity_mask(Gimp.ProcedureSensitivityMask.DRAWABLE)
            if name == FM_ADD_PROC:
                procedure.set_menu_label(_("_Add Filter Mask"))
                procedure.set_documentation(
                    _("Add a shared mask for the layer's non-destructive filters"),
                    _("Adds Smart Filter Begin and End around the filters you apply, and a disabled "
                      "layer mask to paint on. White = filtered, black = original."),
                    name,
                )
            elif name == FM_SYNC_PROC:
                procedure.set_menu_label(_("_Sync Filter Mask"))
                procedure.set_documentation(
                    _("Re-export the filter mask now"),
                    _("Normally automatic; use this if the picture did not follow the mask."),
                    name,
                )
            else:
                procedure.set_menu_label(_("_Remove Filter Mask"))
                procedure.set_documentation(
                    _("Remove the filter mask and its Begin/End filters"),
                    _("Other filters stay on the layer."),
                    name,
                )
            procedure.add_menu_path(FM_MENU)
            procedure.add_menu_path(FM_LAYERS_MENU)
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
