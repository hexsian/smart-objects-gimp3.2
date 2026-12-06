/*
 * Smart FX End (v6: raw mask file, folder monitor, debug_view)
 *
 * v2 result (user, GIMP 3.2.8): mask drives ALL filters between Begin and End, grey is right,
 * parameters ok. FAILED: after rewriting the mask file the picture only updated after toggling
 * the eye; after rotate + sync the effect did not follow the new mask. Cause (suspected):
 * v2 had no gegl_operation_invalidate, so GEGL reused the cached End output.
 * v3 result: monitor fixed the staleness. NEW BUG: mask is right only when the layer equals
 * the canvas (offset 0,0); with a rotated/Adjust layer (negative offset) the mask is displaced.
 * v4: read the mask relative to the input buffer's extent origin (assumes the roi may be in
 * image coordinates while the mask file always starts at the layer's own 0,0), plus a debug
 * line with all rectangles.
 * v4 result (debug lines): input/mask extents both start at 0,0, so the origin shift is a no-op
 * (kept harmless). Wrong only when the NEW layer is bigger than the previous one (rotate/Adjust):
 * correct when unrotated or flipped 180. Suspect: gegl_operation_invalidate(op, NULL, ...) clears
 * only the old bounding box, so tiles outside it keep output computed with the stale mask.
 * v5: invalidate the infinite plane instead.
 * debug_view: 0 = normal, 1 = show the mask End reads (grey), 2 = show the original
 * remembered by Begin. Use to see which of the two inputs is stale after a rotate.
 * v3: a GFileMonitor on mask_path calls gegl_operation_invalidate when the file changes.
 *
 * v1 result (user tested on GIMP 3.2.8): the original handed over by Smart FX
 * Begin works - 50/50 mix correct, follows filter parameters, follows edits.
 *
 * v2: amount is no longer a constant. Per pixel:
 *   out = original + (filtered - original) * mask * amount
 * mask = grayscale image read from "mask_path" (white = filtered, black = original).
 * Empty/unreadable path -> mask = 1 everywhere (full effect).
 *
 * The mask file is re-read whenever its modification time or size changes,
 * checked at the start of every process() call, and a file monitor invalidates the op.
 * The mask is read as "Y' float" (no gamma change: 50% grey stays 0.5).
 * Set HEXSIAN_FX_DEBUG=1 to print what is happening.
 */
#include "config.h"
#include <glib/gi18n-lib.h>
#include <gio/gio.h>
#include <string.h>
#include <math.h>

#ifdef GEGL_PROPERTIES

property_string (tag, _("Tag"), "default")
    description (_("Name shared with the matching Smart FX Begin"))

property_file_path (mask_path, _("Mask file"), "")
    description (_("Raw mask file written by the Smart Filter Mask plug-in: white = filtered, black = original. Empty = everywhere"))

property_int (debug_view, _("Debug view (0 off, 1 mask, 2 original)"), 0)
    value_range (0, 2)

property_double (amount, _("Overall amount"), 1.0)
    description (_("Multiplies the mask. 0 = original only"))
    value_range (0.0, 1.0)

#else

#define GEGL_OP_FILTER
#define GEGL_OP_NAME     smart_fx_end
#define GEGL_OP_C_SOURCE smart-fx-end.c

#include <gegl-op.h>
#include <gegl.h>

typedef struct
{
  gint64      stamp;   /* mtime (usec) combined with size */
  guint32     gen;     /* generation of the file this buffer was built from */
  gboolean    stale;   /* a change event arrived: reload at the next process() */
  gint64      used;    /* monotonic time of the last use (for eviction) */
  GeglBuffer *buffer;  /* "Y' u8" (a quarter of the memory of float), may be NULL on failure */
} MaskEntry;

static GMutex     mask_lock;
static GHashTable *mask_cache = NULL;   /* path -> MaskEntry */
static GHashTable *latest_gen = NULL;   /* path -> newest generation the monitor has seen */
static GHashTable *history    = NULL;   /* path -> History: what each recent generation changed */

#define HIST 32
typedef struct { guint32 gen; gboolean full; GeglRectangle r; } HistEntry;
typedef struct { HistEntry e[HIST]; guint n; } History;

/* mask_lock held */
static HistEntry *
find_hist (History *hh, guint32 gen)
{
  guint i;

  for (i = 0; i < HIST; i++)
    if (hh->e[i].gen == gen)
      return &hh->e[i];
  return NULL;
}

/* what generation gen changed (full = unknown); called once per generation */
static void
record_history (const gchar *path, guint32 gen, gboolean full, const GeglRectangle *r)
{
  History *hh;

  g_mutex_lock (&mask_lock);
  if (!history)
    history = g_hash_table_new_full (g_str_hash, g_str_equal, g_free, g_free);
  hh = g_hash_table_lookup (history, path);
  if (!hh)
    {
      hh = g_new0 (History, 1);
      g_hash_table_insert (history, g_strdup (path), hh);
    }
  if (!find_hist (hh, gen))
    {
      HistEntry *e = &hh->e[hh->n++ % HIST];

      e->gen  = gen;
      e->full = full;
      if (!full)
        e->r = *r;
    }
  g_mutex_unlock (&mask_lock);
}


/* each cached mask is one byte per pixel (33 MB for a 33 MP layer): keep only the last few */
#define MAX_CACHED_MASKS 6

static gboolean debug_on (void) { return g_getenv ("HEXSIAN_FX_DEBUG") != NULL; }

static void
mask_entry_free (gpointer p)
{
  MaskEntry *e = p;
  if (e->buffer) g_object_unref (e->buffer);
  g_free (e);
}

static gint64
file_stamp (const gchar *path)
{
  GFile     *f    = g_file_new_for_path (path);
  GFileInfo *info = g_file_query_info (f, "time::modified,time::modified-usec,standard::size",
                                       G_FILE_QUERY_INFO_NONE, NULL, NULL);
  gint64     s    = -1;

  if (info)
    {
      s = ((gint64) g_file_info_get_attribute_uint64 (info, "time::modified") * 1000000
           + g_file_info_get_attribute_uint32 (info, "time::modified-usec"))
          ^ (gint64) g_file_info_get_size (info);
      g_object_unref (info);
    }
  g_object_unref (f);
  return s;
}

/* Mask file (written by the plug-in, little-endian on every OS):
 *   "HXM3", uint32 stored width, stored height, layer width, layer height, generation,
 *   dirty x, y, w, h (what changed since generation - 1), then
 *   width*height bytes (stored size == layer size).
 * Read through GIO, so non-ASCII paths work on Windows, and no image codec is needed. */
static GeglBuffer *
load_mask (const gchar *path, const MaskEntry *prev, guint32 *gen_out)
{
  GFile            *file = g_file_new_for_path (path);
  GFileInputStream *in   = g_file_read (file, NULL, NULL);
  GeglBuffer       *buf  = NULL;
  guint8            head[40];
  guint32           hdr[9];
  gsize             got = 0;

  *gen_out = 0;
  if (in &&
      g_input_stream_read_all (G_INPUT_STREAM (in), head, sizeof head, &got, NULL, NULL) &&
      got == sizeof head && memcmp (head, "HXM3", 4) == 0)
    {
      guint64  w, h, fw, fh;
      goffset  size = -1;
      gint     i;

      for (i = 0; i < 9; i++)
        {
          guint32 v;

          memcpy (&v, head + 4 + 4 * i, 4);
          hdr[i] = GUINT32_FROM_LE (v);
        }
      w = hdr[0]; h = hdr[1]; fw = hdr[2]; fh = hdr[3];

      if (g_seekable_seek (G_SEEKABLE (in), 0, G_SEEK_END, NULL, NULL))
        size = g_seekable_tell (G_SEEKABLE (in));

      if (w > 0 && h > 0 && w == fw && h == fh && fw <= 1000000 && fh <= 1000000 &&
          size >= 0 && (guint64) size == 40 + w * h)
        {
          GeglRectangle bbox = { 0, 0, (gint) w, (gint) h };
          GeglRectangle dr   = { (gint) hdr[5], (gint) hdr[6], (gint) hdr[7], (gint) hdr[8] };
          const Babl   *u8   = babl_format ("Y' u8");

          *gen_out = hdr[4];

          /* the file is the very next generation of the one we hold and says what
           * changed: read only the rows that contain the change (1-3 MB instead of the
           * whole 33 MB), copy the old buffer (tiles are shared, so this is cheap) and
           * rewrite only that rectangle */
          if (prev && prev->buffer && hdr[4] == prev->gen + 1 && prev->gen != 0 &&
              dr.width > 0 && dr.height > 0 &&
              dr.x >= 0 && dr.y >= 0 &&
              dr.x + dr.width <= (gint) w && dr.y + dr.height <= (gint) h)
            {
              const GeglRectangle *pe = gegl_buffer_get_extent (prev->buffer);

              if (pe->width == (gint) w && pe->height == (gint) h)
                {
                  gsize   span = (gsize) dr.height * w;
                  guchar *rows = g_malloc (span);

                  if (g_seekable_seek (G_SEEKABLE (in), 40 + (goffset) dr.y * (goffset) w,
                                       G_SEEK_SET, NULL, NULL) &&
                      g_input_stream_read_all (G_INPUT_STREAM (in), rows, span, &got, NULL, NULL) &&
                      got == span)
                    {
                      buf = gegl_buffer_dup (prev->buffer);
                      gegl_buffer_set (buf, &dr, 0, u8, rows + dr.x, (gint) w);
                    }
                  g_free (rows);
                }
            }

          if (!buf)
            {
              gsize   total = (gsize) w * h;
              guchar *all   = g_malloc (total);

              if (g_seekable_seek (G_SEEKABLE (in), 40, G_SEEK_SET, NULL, NULL) &&
                  g_input_stream_read_all (G_INPUT_STREAM (in), all, total, &got, NULL, NULL) &&
                  got == total)
                {
                  buf = gegl_buffer_new (&bbox, u8);
                  gegl_buffer_set (buf, &bbox, 0, u8, all, GEGL_AUTO_ROWSTRIDE);
                }
              g_free (all);
            }
        }
    }

  if (in)
    g_object_unref (in);
  g_object_unref (file);
  return buf;
}

/* mask_lock held. Layers come and go during a session; do not keep every mask forever.
 * Buffers still in use by a render hold their own reference, so dropping is safe. */
static void
evict_old_masks (const gchar *keep)
{
  while (g_hash_table_size (mask_cache) > MAX_CACHED_MASKS)
    {
      GHashTableIter it;
      gpointer       k, v;
      gchar         *oldest = NULL;
      gint64         t = G_MAXINT64;

      g_hash_table_iter_init (&it, mask_cache);
      while (g_hash_table_iter_next (&it, &k, &v))
        if (g_strcmp0 (k, keep) != 0 && ((MaskEntry *) v)->used < t)
          {
            t = ((MaskEntry *) v)->used;
            oldest = k;
          }
      if (!oldest)
        break;
      g_hash_table_remove (mask_cache, oldest);
    }
}

/* returns a new reference, or NULL when there is no (usable) mask */
static GeglBuffer *
get_mask (const gchar *path, guint32 *gen_out)
{
  MaskEntry  *e;
  gint64      stamp;
  GeglBuffer *res = NULL;

  if (!path || !*path)
    return NULL;

  stamp = file_stamp (path);
  if (stamp < 0)
    return NULL;

  g_mutex_lock (&mask_lock);
  if (!mask_cache)
    mask_cache = g_hash_table_new_full (g_str_hash, g_str_equal, g_free, mask_entry_free);

  e = g_hash_table_lookup (mask_cache, path);
  if (!e || e->stamp != stamp || e->stale)
    {
      MaskEntry *n = g_new0 (MaskEntry, 1);

      n->stamp  = stamp;
      n->buffer = load_mask (path, e, &n->gen);
      g_hash_table_insert (mask_cache, g_strdup (path), n);
      e = n;
      evict_old_masks (path);
      if (debug_on ())
        g_printerr ("smart-fx-end: (re)loaded mask %s -> %s\n", path, n->buffer ? "ok" : "FAILED");
    }
  e->used = g_get_monotonic_time ();
  if (e->buffer)
    res = g_object_ref (e->buffer);
  if (gen_out)
    *gen_out = e->gen;
  g_mutex_unlock (&mask_lock);
  return res;
}

/* ---- file monitor: invalidate the op when the mask file changes ---- */

/* file systems with 1-2 s time stamps (FAT, HFS+) can keep the same stamp after two
 * quick edits of a same-sized file: a change event always drops the cached copy */
static void
drop_cached (const gchar *path)
{
  g_mutex_lock (&mask_lock);
  if (mask_cache)
    {
      MaskEntry *e = g_hash_table_lookup (mask_cache, path);

      if (e)
        e->stale = TRUE;
    }
  g_mutex_unlock (&mask_lock);
}

static gboolean
is_target (GFile *f, const gchar *base)
{
  gchar   *b;
  gboolean r;

  if (!f)
    return FALSE;
  b = g_file_get_basename (f);
  r = (g_strcmp0 (b, base) == 0);
  g_free (b);
  return r;
}

static void
invalidate_rect (GeglOperation *op, const GeglRectangle *r)
{
  gegl_operation_invalidate (op, r, TRUE);
}

/* Per-op state of the change notifications. Touched from the main loop only. */
typedef struct
{
  guint32       last_gen;   /* generation of the last file we reacted to (0 = none yet) */
  gboolean      full;       /* the pending trailing invalidation must cover everything */
  gboolean      have;       /* ... otherwise it covers union_rect */
  GeglRectangle union_rect;
  guint         timer;
} Trail;

#define TRAILING_MS 700   /* safety net only: the exact stale-tile check does the work; a short delay re-rendered every area a second time while painting */

/* Reads the 40-byte header of the mask file: out[0..8] = stored w, h, layer w, h,
 * generation, dirty x, y, w, h. Returns FALSE if unreadable. */
static gboolean
read_header (const gchar *path, guint32 *out)
{
  GFile            *f  = g_file_new_for_path (path);
  GFileInputStream *in = g_file_read (f, NULL, NULL);
  guint8            buf[40];
  gsize             got = 0;
  gboolean          ok  = FALSE;
  gint              i;

  if (in)
    {
      ok = g_input_stream_read_all (G_INPUT_STREAM (in), buf, sizeof buf, &got, NULL, NULL)
           && got == sizeof buf && memcmp (buf, "HXM3", 4) == 0;
      g_object_unref (in);
    }
  g_object_unref (f);
  if (ok)
    for (i = 0; i < 9; i++)
      {
        guint32 v;

        memcpy (&v, buf + 4 + 4 * i, 4);
        out[i] = GUINT32_FROM_LE (v);
      }
  return ok;
}

static Trail *
get_trail (GeglOperation *op)
{
  Trail *t = g_object_get_data (G_OBJECT (op), "hexsian-trail");

  if (!t)
    {
      t = g_new0 (Trail, 1);
      g_object_set_data_full (G_OBJECT (op), "hexsian-trail", t, g_free);
    }
  return t;
}

/* Tiles that were being rendered while the file changed can be stored in the GEGL cache
 * with the OLD mask (seen as horizontal bands). One more invalidation of the changed area,
 * after the changes have stopped, throws those tiles away. */
static gboolean
trailing_cb (gpointer data)
{
  GeglOperation  *op = data;
  Trail          *t  = get_trail (op);

  t->timer = 0;
  if (debug_on ())
    g_printerr ("smart-fx-end: trailing invalidate (%s)\n", t->full || !t->have ? "all" : "area");
  if (t->full || !t->have)
    {
      GeglRectangle all = gegl_rectangle_infinite_plane ();

      invalidate_rect (op, &all);
    }
  else
    invalidate_rect (op, &t->union_rect);
  t->full = FALSE;
  t->have = FALSE;
  return G_SOURCE_REMOVE;
}

static void
note_change (GeglOperation *op, const GeglRectangle *area /* NULL = everything */)
{
  Trail *t = get_trail (op);

  if (!area)
    t->full = TRUE;
  else if (!t->have)
    {
      t->union_rect = *area;
      t->have = TRUE;
    }
  else
    {
      GeglRectangle u;

      gegl_rectangle_bounding_box (&u, &t->union_rect, area);
      t->union_rect = u;
    }

  if (t->timer)
    g_source_remove (t->timer);
  t->timer = g_timeout_add_full (G_PRIORITY_DEFAULT, TRAILING_MS, trailing_cb,
                                 g_object_ref (op), g_object_unref);
}

static void
on_mask_file_changed (GFileMonitor      *monitor,
                      GFile             *file,
                      GFile             *other,
                      GFileMonitorEvent  ev,
                      gpointer           data)
{
  GeglOperation  *op   = data;
  GeglProperties *o    = GEGL_PROPERTIES (op);
  gchar          *base = o->mask_path ? g_path_get_basename (o->mask_path) : NULL;
  gboolean        hit  = base && (is_target (file, base) || is_target (other, base));

  g_free (base);

  /* the whole folder is watched (a rename over the file replaces its inode, which
   * file watches on macOS/BSD lose); CHANGED is what Windows reports */
  if (hit &&
      (ev == G_FILE_MONITOR_EVENT_CHANGES_DONE_HINT ||
       ev == G_FILE_MONITOR_EVENT_CHANGED           ||
       ev == G_FILE_MONITOR_EVENT_CREATED           ||
       ev == G_FILE_MONITOR_EVENT_MOVED_IN          ||
       ev == G_FILE_MONITOR_EVENT_RENAMED))
    {
      Trail         *t = get_trail (op);
      guint32        h[9];
      GeglRectangle  area = { 0, 0, 0, 0 };
      gboolean       partial = FALSE;

      if (read_header (o->mask_path, h))
        {
          if (h[4] != 0 && h[4] == t->last_gen)
            return;     /* the same write again (one rename gives several events) */

          /* partial only for the very next generation of a full-size file */
          partial = t->last_gen != 0 && h[4] == t->last_gen + 1 &&
                    h[0] == h[2] && h[1] == h[3] && h[7] > 0 && h[8] > 0 &&
                    h[5] + h[7] <= h[2] && h[6] + h[8] <= h[3];
          t->last_gen = h[4];
          g_mutex_lock (&mask_lock);
          if (!latest_gen)
            latest_gen = g_hash_table_new_full (g_str_hash, g_str_equal, g_free, NULL);
          g_hash_table_insert (latest_gen, g_strdup (o->mask_path), GUINT_TO_POINTER (h[4]));
          g_mutex_unlock (&mask_lock);
          if (partial)
            {
              area.x = h[5]; area.y = h[6]; area.width = h[7]; area.height = h[8];
            }
          {
            gboolean valid = h[7] > 0 && h[8] > 0 && h[5] + h[7] <= h[2] && h[6] + h[8] <= h[3];
            GeglRectangle hr = { (gint) h[5], (gint) h[6], (gint) h[7], (gint) h[8] };

            record_history (o->mask_path, h[4], !valid, &hr);
          }
        }
      else
        t->last_gen = 0;

      drop_cached (o->mask_path);
      if (debug_on ())
        g_printerr ("smart-fx-end: [%.3f] mask file changed (gen %u), invalidating %s\n",
                    g_get_monotonic_time () / 1e6, t->last_gen, partial ? "area" : "all");
      if (partial)
        invalidate_rect (op, &area);
      else
        {
          GeglRectangle all = gegl_rectangle_infinite_plane ();

          invalidate_rect (op, &all);
        }
      note_change (op, partial ? &area : NULL);
    }
}

static void
on_mask_path_notify (GObject *object, GParamSpec *pspec, gpointer data)
{
  GeglProperties *o = GEGL_PROPERTIES (GEGL_OPERATION (object));
  GFileMonitor   *m = NULL;

  if (o->mask_path && *o->mask_path)
    {
      GFile *f   = g_file_new_for_path (o->mask_path);
      GFile *dir = g_file_get_parent (f);

      m = dir ? g_file_monitor_directory (dir, G_FILE_MONITOR_WATCH_MOVES, NULL, NULL) : NULL;
      if (dir)
        g_object_unref (dir);
      g_object_unref (f);
      if (m)
        g_signal_connect (m, "changed", G_CALLBACK (on_mask_file_changed), object);
    }

  /* replacing the qdata destroys (cancels + unrefs) the old monitor */
  g_object_set_data_full (object, "hexsian-mask-monitor", m,
                          m ? (GDestroyNotify) g_object_unref : NULL);
}

static void
attach (GeglOperation *operation)
{
  GEGL_OPERATION_CLASS (gegl_op_parent_class)->attach (operation);
  g_signal_connect (operation, "notify::mask-path",
                    G_CALLBACK (on_mask_path_notify), NULL);
  on_mask_path_notify (G_OBJECT (operation), NULL, NULL);
}

static void
prepare (GeglOperation *operation)
{
  const Babl *format = babl_format ("RaGaBaA float");

  gegl_operation_set_format (operation, "input",  format);
  gegl_operation_set_format (operation, "output", format);
}

/* A tile rendered while the mask file was being replaced can end up in GEGL's cache with
 * the OLD mask (horizontal bands, whatever the filter). The monitor records the newest
 * generation it has seen; a tile computed from an older one is invalidated again here.
 * This is exact, unlike a timer, and does not depend on the filters between Begin and End. */
typedef struct { GeglOperation *op; GeglRectangle r; } Redo;

static gboolean
redo_cb (gpointer data)
{
  Redo *d = data;

  if (debug_on ())
    g_printerr ("smart-fx-end: stale tile %d,%d %dx%d re-invalidated\n",
                d->r.x, d->r.y, d->r.width, d->r.height);
  gegl_operation_invalidate (d->op, &d->r, TRUE);
  g_object_unref (d->op);
  g_free (d);
  return G_SOURCE_REMOVE;
}

static void
check_stale (GeglOperation *op, const gchar *path, guint32 used, const GeglRectangle *roi)
{
  guint32       newest = 0;
  GeglRectangle redo   = *roi;
  gboolean      need   = TRUE;

  if (!path || !used)
    return;
  g_mutex_lock (&mask_lock);
  if (latest_gen)
    newest = GPOINTER_TO_UINT (g_hash_table_lookup (latest_gen, path));
  /* generations are only compared for equality: a process that starts fresh picks a random one */
  if (newest && newest != used)
    {
      History *hh = history ? g_hash_table_lookup (history, path) : NULL;

      /* Only the areas changed by the generations this tile missed can be wrong. A tile of
       * a render that started before the change (a 341x3160 strip, say) usually does not
       * even touch them: redo just the overlap, or nothing. */
      if (hh && (guint32) (newest - used) <= HIST)
        {
          GeglRectangle u    = { 0, 0, 0, 0 };
          gboolean      have = FALSE, ok = TRUE;
          guint32       g;

          for (g = used + 1; ok; g++)
            {
              HistEntry *e = find_hist (hh, g);

              if (!e || e->full)
                ok = FALSE;
              else if (!have)
                {
                  u = e->r;
                  have = TRUE;
                }
              else
                {
                  GeglRectangle t;

                  gegl_rectangle_bounding_box (&t, &u, &e->r);
                  u = t;
                }
              if (g == newest)
                break;
            }
          if (ok && have)
            need = gegl_rectangle_intersect (&redo, roi, &u);
        }
    }
  else
    need = FALSE;
  g_mutex_unlock (&mask_lock);

  if (need)
    {
      Redo *d = g_new0 (Redo, 1);

      d->op = g_object_ref (op);
      d->r  = redo;
      g_idle_add (redo_cb, d);
    }
}

static gpointer
dup_ref (gpointer data, gpointer user_data)
{
  return data ? g_object_ref (data) : NULL;   /* called with NULL when nothing is stored */
}

/* Pixels handled per step: the float work arrays are 16 + 16 + 4 bytes per pixel, so a
 * 256 K-pixel strip needs about 9 MB however big the requested area is (an export or a
 * flatten asks for the whole 33 MP layer at once: 1.2 GB without strips). */
#define STRIP_PIXELS (1 << 18)

static gboolean
process (GeglOperation       *operation,
         GeglBuffer          *input,
         GeglBuffer          *output,
         const GeglRectangle *roi,
         gint                 level)
{
  GeglProperties *o    = GEGL_PROPERTIES (operation);
  gchar          *key  = g_strconcat ("hexsian-fx-orig:", o->tag ? o->tag : "default", NULL);
  GeglBuffer     *orig = g_object_dup_data (G_OBJECT (gegl_config ()), key, dup_ref, NULL);
  guint32         used_gen = 0;
  GeglBuffer     *mask = get_mask (o->mask_path, &used_gen);
  const Babl     *fmt  = babl_format ("RaGaBaA float");
  const GeglRectangle *ie = gegl_buffer_get_extent (input);
  gint            rows, y0;
  gfloat         *f, *r, *m = NULL;

  g_free (key);

  if (!orig)
    {
      if (debug_on ())
        g_printerr ("smart-fx-end: no original found for tag '%s'\n", o->tag);
      gegl_buffer_copy (input, roi, GEGL_ABYSS_NONE, output, roi);
      if (mask) g_object_unref (mask);
      return TRUE;
    }

  rows = MAX (1, STRIP_PIXELS / MAX (1, roi->width));
  rows = MIN (rows, roi->height);
  f = g_new (gfloat, (gsize) roi->width * rows * 4);
  r = g_new (gfloat, (gsize) roi->width * rows * 4);
  if (mask)
    m = g_new (gfloat, (gsize) roi->width * rows);

  for (y0 = 0; y0 < roi->height; y0 += rows)
    {
      GeglRectangle sr = { roi->x, roi->y + y0, roi->width, MIN (rows, roi->height - y0) };
      gint          n  = sr.width * sr.height;
      gint          i, c;

      gegl_buffer_get (input, &sr, 1.0, fmt, f, GEGL_AUTO_ROWSTRIDE, GEGL_ABYSS_NONE);
      gegl_buffer_get (orig,  &sr, 1.0, fmt, r, GEGL_AUTO_ROWSTRIDE, GEGL_ABYSS_NONE);

      if (m)
        {
          /* the mask file starts at the layer's own (0,0); outside the mask extent
           * this reads 0, so the original stays (ABYSS_NONE) */
          GeglRectangle mr = sr;

          mr.x -= ie->x;
          mr.y -= ie->y;
          gegl_buffer_get (mask, &mr, 1.0, babl_format ("Y' float"), m,
                           GEGL_AUTO_ROWSTRIDE, GEGL_ABYSS_NONE);
        }

      if (o->debug_view == 1)
        {
          for (i = 0; i < n; i++)
            {
              gfloat v = m ? m[i] : 1.0f;

              f[i * 4 + 0] = f[i * 4 + 1] = f[i * 4 + 2] = v;
              f[i * 4 + 3] = 1.0f;
            }
        }
      else if (o->debug_view == 2)
        {
          for (i = 0; i < n * 4; i++)
            f[i] = r[i];
        }
      else
        {
          for (i = 0; i < n; i++)
            {
              gfloat k = (m ? m[i] : 1.0f) * (gfloat) o->amount;

              for (c = 0; c < 4; c++)
                f[i * 4 + c] = r[i * 4 + c] + (f[i * 4 + c] - r[i * 4 + c]) * k;
            }
        }

      gegl_buffer_set (output, &sr, 0, fmt, f, GEGL_AUTO_ROWSTRIDE);
    }

  g_free (f);
  g_free (r);
  g_free (m);
  g_object_unref (orig);
  if (mask) g_object_unref (mask);
  if (debug_on ())
    {
      static guint32 last_logged = 0;

      if (used_gen != last_logged)
        {
          last_logged = used_gen;
          g_printerr ("smart-fx-end: [%.3f] first tile of gen %u rendered\n",
                      g_get_monotonic_time () / 1e6, used_gen);
        }
    }
  check_stale (operation, o->mask_path, used_gen, roi);
  return TRUE;
}

static void
gegl_op_class_init (GeglOpClass *klass)
{
  GeglOperationClass       *operation_class = GEGL_OPERATION_CLASS (klass);
  GeglOperationFilterClass *filter_class    = GEGL_OPERATION_FILTER_CLASS (klass);

  filter_class->process    = process;
  operation_class->prepare = prepare;
  operation_class->attach  = attach;

  gegl_operation_class_set_keys (operation_class,
    "name",            "hexsian:smart-fx-end",
    "title",           _("Smart FX End"),
    "categories",      "generic",
    "reference-hash",  "smartfxendtest0007",
    "description",     _("Blend the filtered image with the original through a mask file"),
    "gimp:menu-path",  "<Image>/Filters/Generic",
    "gimp:menu-label", _("Smart FX End..."),
    NULL);
}

#endif
