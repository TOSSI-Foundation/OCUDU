# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI


add_library(ocudu_radio STATIC
        plugin_radio_factory.cpp
        radio_factory.cpp)

set(OCUDU_RADIO_DEFINITIONS "")
set(OCUDU_RADIO_LIBRARIES "")

add_subdirectory(realtime_loopback)
list(APPEND OCUDU_RADIO_LIBRARIES ocudu_radio_realtime_loopback)

if (ENABLE_RFSIM)
    add_subdirectory(rfsimulator)
    list(APPEND OCUDU_RADIO_DEFINITIONS -DENABLE_RFSIMULATOR)
    list(APPEND OCUDU_RADIO_LIBRARIES ocudu_radio_rfsimulator)

    if (ZEROMQ_FOUND)
        add_subdirectory(sionna)
        list(APPEND OCUDU_RADIO_DEFINITIONS -DENABLE_SIONNA)
        list(APPEND OCUDU_RADIO_LIBRARIES ocudu_radio_sionna)
    else ()
        message(STATUS "Sionna driver skipped: ZeroMQ absent, the CIR receiver needs it")
    endif ()
endif (ENABLE_RFSIM)

if (UHD_FOUND AND ENABLE_UHD)
    # The UHD library uses RTTI
    set(CMAKE_CXX_FLAGS "${CMAKE_CXX_FLAGS} -frtti")
    add_subdirectory(uhd)
    list(APPEND OCUDU_RADIO_DEFINITIONS -DENABLE_UHD)
    list(APPEND OCUDU_RADIO_LIBRARIES ocudu_radio_uhd)
endif (UHD_FOUND AND ENABLE_UHD)

if (ZEROMQ_FOUND AND ENABLE_ZEROMQ)
    add_subdirectory(zmq)
    list(APPEND OCUDU_RADIO_DEFINITIONS -DENABLE_ZMQ)
    list(APPEND OCUDU_RADIO_LIBRARIES ocudu_radio_zmq)
endif (ZEROMQ_FOUND AND ENABLE_ZEROMQ)

if (Sidekiq_FOUND AND ENABLE_SIDEKIQ)
    add_subdirectory(sidekiq)
    list(APPEND OCUDU_RADIO_DEFINITIONS -DENABLE_SIDEKIQ)
    list(APPEND OCUDU_RADIO_LIBRARIES ocudu_radio_sidekiq)
endif (Sidekiq_FOUND AND ENABLE_SIDEKIQ)

add_definitions(${OCUDU_RADIO_DEFINITIONS})
target_link_libraries(ocudu_radio ${OCUDU_RADIO_LIBRARIES} ocudulog dl)

add_to_exported_libs(ocudu_radio)
