project('smart-fx-begin-end', 'c', version: '0.1', default_options: ['c_std=gnu11'])

gegl_dep = dependency('gegl-0.4')
glib_dep = dependency('glib-2.0')
gio_dep  = dependency('gio-2.0')

conf = configuration_data()
conf.set_quoted('GETTEXT_PACKAGE', 'smart-fx')
configure_file(output: 'config.h', configuration: conf)

foreach n : ['smart-fx-begin', 'smart-fx-end']
  shared_library(n, n + '.c',
    dependencies: [gegl_dep, glib_dep, gio_dep],
    include_directories: include_directories('.'),
    name_prefix: '',
    install: false)
endforeach
