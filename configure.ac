# If not stated otherwise in this file or this component's LICENSE file the
# following copyright and licenses apply:
#
# Copyright 2026 RDK Management
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

AC_PREREQ([2.69])
AC_INIT([rdkb-halif-test-ethsw], [1.0])
AC_CONFIG_SRCDIR([dispatcher/src/ethswhal_apis.c])
AC_CONFIG_AUX_DIR([build-aux])
AM_INIT_AUTOMAKE([foreign subdir-objects -Wall nostdinc])
AC_PROG_CC
AM_PROG_AR
AC_PROG_RANLIB
AC_PROG_INSTALL

# Append, rather than replace, the toolchain flags. Do not enable GNU C extensions.
CFLAGS="$CFLAGS -std=c11"
AC_MSG_CHECKING([for ISO C11 support])
AC_COMPILE_IFELSE([AC_LANG_SOURCE([[
#if !defined(__STDC_VERSION__) || __STDC_VERSION__ < 201112L
#error ISO C11 is required
#endif
_Static_assert(_Generic(1, int: 1, default: 0), "C11 required");
int main(void) { return 0; }
]])], [AC_MSG_RESULT([yes])],
    [AC_MSG_FAILURE([a compiler supporting -std=c11 is required])])

AC_ARG_VAR([ETHSW_HAL_LIB], [BSP HAL file; takes precedence over ETHSW_HAL_LIBRARY])
AC_ARG_VAR([ETHSW_HAL_LIBRARY], [legacy BSP HAL file override])
AC_ARG_VAR([ETHSW_HAL_INCLUDE_DIR], [directory containing BSP ccsp_hal_ethsw.h])
AC_ARG_VAR([ETHSW_HAL_DEFINITIONS], [server-only definitions, separated by semicolons, without -D])
AC_ARG_VAR([COMMON_LIB], [additional server libraries, separated by semicolons])
AC_ARG_ENABLE([wan-manager],
    [AS_HELP_STRING([--enable-wan-manager], [enable WAN manager interfaces (default: no)])],
    [], [enable_wan_manager=no])
AC_ARG_ENABLE([auto-port-switch],
    [AS_HELP_STRING([--enable-auto-port-switch], [enable automatic port switching (default: no)])],
    [], [enable_auto_port_switch=no])
AS_CASE([$enable_wan_manager], [yes|no], [],
    [AC_MSG_ERROR([--enable-wan-manager accepts only yes or no])])
AS_CASE([$enable_auto_port_switch], [yes|no], [],
    [AC_MSG_ERROR([--enable-auto-port-switch accepts only yes or no])])

# These helpers are local to this standalone repository: no custom m4 file.
# Quote one shell argument for generated compiler commands and Makefile rules.
vts_quote () {
    printf '"%s"' "$(printf '%s' "[$]1" | sed 's/[[\\$`"]]/\\&/g')"
}
vts_absolute () {
    (cd "$(dirname "[$]1")" && printf '%s/%s\n' "$PWD" "$(basename "[$]1")")
}
vts_find_library () {
    for vts_name in "[$]@"; do
        for vts_ext in so a; do
            vts_file=$(eval "$CC $CFLAGS $CPPFLAGS $LDFLAGS -print-file-name=lib$vts_name.$vts_ext" 2>/dev/null)
            if test -f "$vts_file"; then
                vts_absolute "$vts_file"
                return 0
            fi
        done
    done
    return 1
}
vts_find_header () {
    vts_header=[$]1
    shift
    for vts_suffix in "" "[$]@"; do
        vts_include=${vts_suffix:+$vts_suffix/}$vts_header
        vts_path=$(
            printf '#include <%s>\n' "$vts_include" |
                eval "$CC $CPPFLAGS $CFLAGS -E -x c -" 2>/dev/null |
                sed -n 's/^# [[0-9]][[0-9]]* "\(.*\)".*/\1/p' |
                while IFS= read -r vts_marker; do
                    case "$vts_marker" in
                        */"$vts_header")
                            if test -f "$vts_marker"; then
                                vts_absolute "$vts_marker"
                                break
                            fi ;;
                    esac
                done
        )
        if test -n "$vts_path"; then
            dirname "$vts_path"
            return 0
        fi
    done
    return 1
}
vts_definitions () (
    IFS=';'
    set -f
    for vts_item in [$]1; do
        test -z "$vts_item" || { vts_quote "-D$vts_item"; printf ' '; }
    done
)
vts_libraries () (
    IFS=';'
    set -f
    for vts_item in [$]1; do
        test -n "$vts_item" || continue
        case "$vts_item" in
            -*) ;;
            */*|*.a|*.so|*.so.*)
                vts_item=$(vts_absolute "$vts_item") || exit 1 ;;
            *) vts_item="-l$vts_item" ;;
        esac
        vts_quote "$vts_item"
        printf ' '
    done
)

test -n "$ETHSW_HAL_INCLUDE_DIR" ||
    ETHSW_HAL_INCLUDE_DIR=$(vts_find_header ccsp_hal_ethsw.h ethsw ccsp hal)
test -n "$ETHSW_HAL_LIB" || ETHSW_HAL_LIB=$ETHSW_HAL_LIBRARY
test -n "$ETHSW_HAL_LIB" ||
    ETHSW_HAL_LIB=$(vts_find_library hal_ethsw ethsw_hal)
AS_IF([test ! -f "$ETHSW_HAL_INCLUDE_DIR/ccsp_hal_ethsw.h" ||
       test ! -f "$ETHSW_HAL_LIB"],
    [AC_MSG_ERROR([EthSW requires a BSP HAL: set ETHSW_HAL_LIB and ETHSW_HAL_INCLUDE_DIR, or supply toolchain search paths])])
ETHSW_HAL_LIB=$(vts_absolute "$ETHSW_HAL_LIB")
ETHSW_HAL_INCLUDE_DIR=$(cd "$ETHSW_HAL_INCLUDE_DIR" && pwd)
ETHSW_HAL_CPPFLAGS="-I$(vts_quote "$ETHSW_HAL_INCLUDE_DIR")"
ETHSW_HAL_LIBS="$(vts_quote "$ETHSW_HAL_LIB") $(vts_libraries "$COMMON_LIB")"
ETHSW_SERVER_DEFINITIONS=$(vts_definitions "$ETHSW_HAL_DEFINITIONS")
AS_IF([test "$enable_wan_manager" = yes],
    [ETHSW_SERVER_DEFINITIONS="$ETHSW_SERVER_DEFINITIONS -DFEATURE_RDKB_WAN_MANAGER"])
AS_IF([test "$enable_auto_port_switch" = yes],
    [ETHSW_SERVER_DEFINITIONS="$ETHSW_SERVER_DEFINITIONS -DFEATURE_RDKB_AUTO_PORT_SWITCH"])

# Keep dependency flags out of global LIBS/CPPFLAGS and thus out of the CLI.
AC_SUBST([ETHSW_HAL_CPPFLAGS])
AC_SUBST([ETHSW_HAL_LIBS])
AC_SUBST([ETHSW_SERVER_DEFINITIONS])
AC_CONFIG_FILES([Makefile])
AC_OUTPUT
 
