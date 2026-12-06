#!/usr/bin/env python3
#
# Smart Filter Mask guard: starts the Smart Filter Mask watcher again when GIMP killed it.
#
# GIMP kills a plug-in that asks for tiles of a drawable that was removed from the image
# (Ctrl+Z, or a jump in the Undo History, while the watcher is in the middle of reading the
# layer mask: "tried reading from drawable N which was removed from the image (killing)").
# The watcher then stays dead until GIMP is restarted. This guard never reads pixels, so it
# cannot be killed that way: it watches the heartbeat file the watcher touches every second
# and, when it goes stale, runs the watcher procedure again.
#
# Install it next to smart-filter-mask, in its own folder (plug-ins/smart-filter-mask-guard/).
# STATUS: written without access to GIMP. UNVERIFIED: running a persistent procedure through
# the PDB (Gimp.get_pdb().lookup_procedure(...).run(...)) returns once the watcher is ready.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 3 of the License, or
# (at your option) any later version.

import os
import sys
import time

import gi

gi.require_version("Gimp", "3.0")
from gi.repository import Gimp, GLib

GUARD_PROC = "smart-filter-mask-guard"
WATCHER_PROCS = ("smart-object-watcher", "smart-filter-mask-watcher")   # merged plug-in first, standalone second
HEARTBEAT = os.path.join(GLib.get_user_cache_dir(), "gimp-smart-filter-mask", "watcher.alive")
CHECK_MS = 2000
STALE_S = 6.0            # the watcher touches the file every second
GRACE_S = 20.0           # after our own start, and after each restart, give the watcher time
DEBUG = os.environ.get("SMART_FILTER_MASK_DEBUG") is not None


def should_restart(heartbeat_mtime, now_wall, started_wall, last_try_wall):
    """True when the watcher looks dead: no heartbeat newer than STALE_S, and we neither just
    started nor just tried to start it. heartbeat_mtime is None when the file is missing."""
    if now_wall - max(started_wall, last_try_wall) < GRACE_S:
        return False
    newest = heartbeat_mtime if heartbeat_mtime is not None else 0.0
    return now_wall - newest >= STALE_S


def start_watcher():
    pdb = Gimp.get_pdb()
    for name in WATCHER_PROCS:
        proc = pdb.lookup_procedure(name)
        if proc is not None:
            proc.run(proc.create_config())
            return True
    return False


def run_guard(procedure, config, data):
    procedure.persistent_ready()
    procedure.get_plug_in().persistent_enable()
    started = time.time()
    last_try = [0.0]

    def tick():
        try:
            try:
                mtime = os.path.getmtime(HEARTBEAT)
            except OSError:
                mtime = None
            now = time.time()
            if should_restart(mtime, now, started, last_try[0]):
                last_try[0] = now
                ok = start_watcher()
                if DEBUG:
                    sys.stderr.write("[smart-filter-mask-guard] watcher looked dead, restart: %s\n" % ok)
        except Exception as e:
            sys.stderr.write("[smart-filter-mask-guard] %s\n" % e)
        GLib.timeout_add(CHECK_MS, tick)
        return False

    GLib.timeout_add(CHECK_MS, tick)
    GLib.MainLoop().run()
    return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS, GLib.Error())


class SmartFilterMaskGuard(Gimp.PlugIn):
    def do_query_procedures(self):
        return [GUARD_PROC]

    def do_create_procedure(self, name):
        procedure = Gimp.Procedure.new(self, name, Gimp.PDBProcType.PERSISTENT, run_guard, None)
        procedure.set_attribution("GIMPhoto", "GIMPhoto and gimp-setup contributors", "2026")
        procedure.set_documentation(
            "Smart Filter Mask guard",
            "Starts the Smart Filter Mask watcher again if GIMP killed it.",
            name,
        )
        return procedure


Gimp.main(SmartFilterMaskGuard.__gtype__, sys.argv)
