cmake_minimum_required(VERSION 3.29)

if(CMAKE_SOURCE_DIR STREQUAL CMAKE_BINARY_DIR)
    message(FATAL_ERROR
            "In-source builds are not supported. Build into build/<preset-name>/ instead, which is "
            "what the presets already do:\n"
            "    cmake --preset linux-debug-clang\n"
            "Remove the CMakeCache.txt and CMakeFiles/ this attempt just created before retrying.")
endif()

file(READ "${CMAKE_CURRENT_SOURCE_DIR}/../.release-please-manifest.json" RELEASE_PLEASE_MANIFEST)
string(JSON PROJECT_VERSION GET ${RELEASE_PLEASE_MANIFEST} "launcher")
message(STATUS "LiaraLauncher version: ${PROJECT_VERSION}")

# project(VERSION) takes numbers alone. The suffix of a pre-release, `-alpha.N`, is kept for the version string.
set(LIARA_LAUNCHER_FULL_VERSION "${PROJECT_VERSION}")
string(REGEX REPLACE "-.*$" "" PROJECT_VERSION "${PROJECT_VERSION}")

project(LiaraLauncher
        VERSION ${PROJECT_VERSION}
        DESCRIPTION "Liara Engine launcher"
        LANGUAGES CXX)

configure_file(
        "${CMAKE_CURRENT_SOURCE_DIR}/include/liara/launcher/config.h.in"
        "${CMAKE_CURRENT_BINARY_DIR}/generated/config.h"
        @ONLY)

if(NOT TARGET Liara::Interfaces)
    message(FATAL_ERROR
            "Liara::Interfaces is not available. Build the launcher through the workspace superbuild "
            " (see https://liara-engine.liara-engine-documentation.workers.dev/liara/latest/guides/bootstrap)")
endif()

if(NOT TARGET Liara::Core)
    find_package(LiaraCore REQUIRED)
    if(NOT TARGET Liara::Core)
        message(FATAL_ERROR "Liara::Core is not available. Build the launcher through the workspace superbuild "
                " (see https://liara-engine.liara-engine-documentation.workers.dev/liara/latest/guides/bootstrap)")
    endif()
endif()

if(NOT TARGET Liara::Platform)
    find_package(LiaraPlatform REQUIRED)
    if(NOT TARGET Liara::Platform)
        message(FATAL_ERROR "Liara::Platform is not available. Build the launcher through the workspace superbuild "
                " (see https://liara-engine.liara-engine-documentation.workers.dev/liara/latest/guides/bootstrap)")
    endif()
endif()

if(NOT TARGET Liara::Renderer)
    find_package(LiaraRenderer REQUIRED)
    if(NOT TARGET Liara::Renderer)
        message(FATAL_ERROR "Liara::Renderer is not available. Build the launcher through the workspace superbuild "
                " (see https://liara-engine.liara-engine-documentation.workers.dev/liara/latest/guides/bootstrap)")
    endif()
endif()


add_executable(liara_launcher "${CMAKE_CURRENT_SOURCE_DIR}/src/main.cpp")

liara_configure_target(liara_launcher)

target_include_directories(liara_launcher PRIVATE
        "${CMAKE_CURRENT_SOURCE_DIR}/include"
        "${CMAKE_CURRENT_BINARY_DIR}/generated")

if(LIARA_MODULE_LOADING STREQUAL "runtime")
    target_link_libraries(liara_launcher PRIVATE Liara::Interfaces Liara::Framework)

    foreach(module IN ITEMS liara_core liara_platform liara_renderer)
        if(TARGET ${module})
            add_dependencies(liara_launcher ${module})
        endif()
    endforeach()
else()
    target_link_libraries(liara_launcher PRIVATE
            Liara::Interfaces Liara::Framework Liara::Core Liara::Platform Liara::Renderer)
endif()

set_target_properties(liara_launcher PROPERTIES
        CXX_STANDARD          20
        CXX_STANDARD_REQUIRED ON
        CXX_EXTENSIONS        OFF)

# A release publishes the launcher built with a -runtime preset (ADR 0023). `liara.sh compose` puts it beside the
# released modules, which it finds through its $ORIGIN runpath.
include(GNUInstallDirs)
install(TARGETS liara_launcher RUNTIME DESTINATION ${CMAKE_INSTALL_BINDIR} COMPONENT launcher-runtime)

add_test(NAME launcher_smoke COMMAND liara_launcher --smoke)
set_tests_properties(launcher_smoke PROPERTIES LABELS "integration" TIMEOUT 30)

# A bad option is refused before anything is loaded, so these run headless, in CI.
add_test(NAME launcher_rejects_zero_frames COMMAND liara_launcher --frames 0)
add_test(NAME launcher_rejects_unknown_option COMMAND liara_launcher --no-such-option)
set_tests_properties(launcher_rejects_zero_frames launcher_rejects_unknown_option PROPERTIES
        LABELS "integration" TIMEOUT 30 WILL_FAIL TRUE)

# The whole stack for a bounded run: a window, a surface, a swapchain, 120 frames, and a clean shutdown. Any warning or
# error from the renderer fails it, validation messages included.
add_test(NAME launcher_present COMMAND liara_launcher --frames 120)
set_tests_properties(launcher_present PROPERTIES
        LABELS "gpu;display" TIMEOUT 30
        FAIL_REGULAR_EXPRESSION "\\[liara-renderer\\] (warning|error):")

add_subdirectory(tests)
