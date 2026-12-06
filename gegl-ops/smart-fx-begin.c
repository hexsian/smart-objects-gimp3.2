/*
 * Smart FX Begin
 *
 * Passes the image through unchanged and remembers the ORIGINAL image
 * (the input of this op) under "tag". "Smart FX End" later reads it back.
 * The two ops live in different .so files, so the hand-over goes through a
 * GObject qdata slot on the global gegl_config() object (visible to both).
 *
 * copy_mode = FALSE : keep a reference to the input buffer (default, no extra memory).
 * copy_mode = TRUE  : keep a private copy, filled chunk by chunk (uses a layer-sized
 *                     float buffer: 528 MB for 33 MP).
 */
#include "config.h"
#include <glib/gi18n-lib.h>

#ifdef GEGL_PROPERTIES

property_string (tag, _("Tag"), "default")
    description (_("Name shared with the matching Smart FX End"))

property_boolean (copy_mode, _("Keep a private copy"), FALSE)
    description (_("Safer but uses more memory"))

#else

#define GEGL_OP_FILTER
#define GEGL_OP_NAME     smart_fx_begin
#define GEGL_OP_C_SOURCE smart-fx-begin.c

#include <gegl-op.h>
#include <gegl.h>

static GMutex     copy_lock;
static GMutex     tag_lock;
static GHashTable *tag_count = NULL;     /* tag -> number of live Begin instances */
static void     (*parent_finalize) (GObject *) = NULL;

static void
prepare (GeglOperation *operation)
{
  const Babl *format = babl_format ("RaGaBaA float");

  gegl_operation_set_format (operation, "input",  format);
  gegl_operation_set_format (operation, "output", format);
}

static gchar *
slot_key (const gchar *tag)
{
  return g_strconcat ("hexsian-fx-orig:", tag ? tag : "default", NULL);
}

/* The original image is kept in a global slot so End can find it. When the last Begin
 * with a tag goes away (filter mask removed, layer closed) the slot is emptied, so the
 * layer-sized buffer it holds is not kept alive for the rest of the session. */
static void
count_tag (const gchar *tag, gint delta)
{
  gpointer val;
  gint     n;

  g_mutex_lock (&tag_lock);
  if (!tag_count)
    tag_count = g_hash_table_new_full (g_str_hash, g_str_equal, g_free, NULL);
  val = g_hash_table_lookup (tag_count, tag);
  n   = GPOINTER_TO_INT (val) + delta;
  if (n > 0)
    g_hash_table_insert (tag_count, g_strdup (tag), GINT_TO_POINTER (n));
  else
    {
      gchar *key = slot_key (tag);

      g_hash_table_remove (tag_count, tag);
      g_object_set_data (G_OBJECT (gegl_config ()), key, NULL);   /* unrefs the buffer */
      g_free (key);
    }
  g_mutex_unlock (&tag_lock);
}

/* the tag can be set after the node is created, so register on first use */
static void
register_tag (GeglOperation *op, const gchar *tag)
{
  const gchar *t = tag ? tag : "default";
  gchar       *old;

  g_mutex_lock (&tag_lock);
  old = g_object_get_data (G_OBJECT (op), "hexsian-counted-tag");
  if (old && g_strcmp0 (old, t) == 0)
    {
      g_mutex_unlock (&tag_lock);
      return;
    }
  g_mutex_unlock (&tag_lock);

  count_tag (t, +1);
  g_mutex_lock (&tag_lock);
  old = g_object_steal_data (G_OBJECT (op), "hexsian-counted-tag");
  g_object_set_data_full (G_OBJECT (op), "hexsian-counted-tag", g_strdup (t), g_free);
  g_mutex_unlock (&tag_lock);
  if (old)
    {
      count_tag (old, -1);
      g_free (old);
    }
}

static void
finalize_op (GObject *object)
{
  gchar *t = g_object_steal_data (object, "hexsian-counted-tag");

  if (t)
    {
      count_tag (t, -1);
      g_free (t);
    }
  parent_finalize (object);
}

static gboolean
process (GeglOperation       *operation,
         GeglBuffer          *input,
         GeglBuffer          *output,
         const GeglRectangle *roi,
         gint                 level)
{
  GeglProperties *o   = GEGL_PROPERTIES (operation);
  GObject        *slot = G_OBJECT (gegl_config ());
  gchar          *key  = slot_key (o->tag);

  register_tag (operation, o->tag);

  /* 1. pass-through */
  gegl_buffer_copy (input, roi, GEGL_ABYSS_NONE, output, roi);

  /* 2. remember the original */
  if (!o->copy_mode)
    {
      if (g_object_get_data (slot, key) != (gpointer) input)
        g_object_set_data_full (slot, key, g_object_ref (input), g_object_unref);
    }
  else
    {
      GeglBuffer *store;

      g_mutex_lock (&copy_lock);
      store = g_object_get_data (slot, key);
      if (!store ||
          !gegl_rectangle_equal (gegl_buffer_get_extent (store),
                                 gegl_buffer_get_extent (input)))
        {
          store = gegl_buffer_new (gegl_buffer_get_extent (input),
                                   babl_format ("RaGaBaA float"));
          g_object_set_data_full (slot, key, store, g_object_unref);
        }
      gegl_buffer_copy (input, roi, GEGL_ABYSS_NONE, store, roi);
      g_mutex_unlock (&copy_lock);
    }

  g_free (key);
  return TRUE;
}

static void
gegl_op_class_init (GeglOpClass *klass)
{
  GeglOperationClass       *operation_class = GEGL_OPERATION_CLASS (klass);
  GeglOperationFilterClass *filter_class    = GEGL_OPERATION_FILTER_CLASS (klass);

  parent_finalize = G_OBJECT_CLASS (klass)->finalize;
  G_OBJECT_CLASS (klass)->finalize = finalize_op;

  filter_class->process     = process;
  operation_class->prepare  = prepare;

  gegl_operation_class_set_keys (operation_class,
    "name",            "hexsian:smart-fx-begin",
    "title",           _("Smart FX Begin"),
    "categories",      "generic",
    "reference-hash",  "smartfxbegintest0001",
    "description",     _("Remember the original image for Smart FX End"),
    "gimp:menu-path",  "<Image>/Filters/Generic",
    "gimp:menu-label", _("Smart FX Begin..."),
    NULL);
}

#endif
