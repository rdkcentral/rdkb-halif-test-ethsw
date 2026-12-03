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

# nostdinc omits implicit source includes so BSP headers come first.
AM_CPPFLAGS = -I"$(srcdir)/cli" -I"$(srcdir)/dispatcher/include"

noinst_LIBRARIES = libethsw_transport.a
libethsw_transport_a_SOURCES = dispatcher/src/vl_transport.c
noinst_HEADERS = cli/vl_generic.h dispatcher/include/vl_common.h \
    dispatcher/include/ethswhal_apis.h

bin_PROGRAMS = ethsw_cli ethsw_vl
ethsw_cli_SOURCES = cli/ethsw_vl_cli.c dispatcher/src/ethsw_vl_main.c
ethsw_cli_CPPFLAGS = $(AM_CPPFLAGS)
ethsw_cli_LDADD = libethsw_transport.a

ethsw_vl_SOURCES = dispatcher/src/ethsw_vl_main.c \
    dispatcher/src/vl_server.c dispatcher/src/ethswhal_apis.c
ethsw_vl_CPPFLAGS = $(ETHSW_HAL_CPPFLAGS) $(AM_CPPFLAGS) \
    -DVL_SERVER $(ETHSW_SERVER_DEFINITIONS)
ethsw_vl_LDADD = libethsw_transport.a $(ETHSW_HAL_LIBS)

# Only the executables are installed; the BSP retains ownership of its HAL.
EXTRA_DIST = LICENSE
 
