# The launcher's own main.cpp against three stub modules, one of which was built against the next major of the ABI. It
# has to refuse before it calls any of them, whether it linked them or opened them, so the same test runs under every
# preset. Nothing here needs a display or a GPU.
#
# The stubs carry the real modules' file names, which is what the launcher opens under `-runtime`, so they and their
# launcher live in a directory of their own.
set(stub_dir "abi-mismatch")
set(stub_targets "")

foreach(name IN ITEMS Core Platform Renderer)
    string(TOLOWER "${name}" lower)
    string(TOUPPER "${name}" upper)
    set(target liara_${lower}_stub)

    add_library(${target} ModuleStub.cpp)
    liara_configure_target(${target})
    target_link_libraries(${target} PUBLIC Liara::Interfaces)
    target_compile_definitions(${target}
            PUBLIC  LIARA_${upper}_$<IF:$<BOOL:${BUILD_SHARED_LIBS}>,SHARED,STATIC>
            PRIVATE LIARA_${upper}_BUILD LIARA_STUB_${upper} LIARA_STUB_NAME="${name}"
                    LIARA_STUB_NEXT_MAJOR=$<IF:$<STREQUAL:${name},Core>,true,false>)
    set_target_properties(${target} PROPERTIES
            OUTPUT_NAME liara_${lower}
            RUNTIME_OUTPUT_DIRECTORY "${CMAKE_RUNTIME_OUTPUT_DIRECTORY}/${stub_dir}"
            LIBRARY_OUTPUT_DIRECTORY "${CMAKE_LIBRARY_OUTPUT_DIRECTORY}/${stub_dir}"
            ARCHIVE_OUTPUT_DIRECTORY "${CMAKE_ARCHIVE_OUTPUT_DIRECTORY}/${stub_dir}")
    list(APPEND stub_targets ${target})
endforeach()

add_executable(liara_launcher_abi_mismatch "${LiaraLauncher_SOURCE_DIR}/src/main.cpp")
liara_configure_target(liara_launcher_abi_mismatch)
target_include_directories(liara_launcher_abi_mismatch PRIVATE
        "${LiaraLauncher_SOURCE_DIR}/include"
        "${LiaraLauncher_BINARY_DIR}/generated")
target_link_libraries(liara_launcher_abi_mismatch PRIVATE Liara::Interfaces Liara::Framework)
if(LIARA_MODULE_LOADING STREQUAL "runtime")
    add_dependencies(liara_launcher_abi_mismatch ${stub_targets})
else()
    target_link_libraries(liara_launcher_abi_mismatch PRIVATE ${stub_targets})
endif()
set_target_properties(liara_launcher_abi_mismatch PROPERTIES
        RUNTIME_OUTPUT_DIRECTORY "${CMAKE_RUNTIME_OUTPUT_DIRECTORY}/${stub_dir}")

add_test(NAME launcher_refuses_abi_mismatch
        COMMAND ${CMAKE_COMMAND}
            -DLAUNCHER=$<TARGET_FILE:liara_launcher_abi_mismatch>
            -DMODE=${LIARA_MODULE_LOADING}
            -P "${CMAKE_CURRENT_SOURCE_DIR}/ExpectAbiMismatch.cmake")
set_tests_properties(launcher_refuses_abi_mismatch PROPERTIES LABELS "integration" TIMEOUT 30)

# The composition tool is Python and belongs to no CMake project of its own. It runs on Linux only, and asks the oracle
# the workspace has just built, so its tests follow the compatibility rule of the headers.
if(NOT WIN32)
    find_package(Python3 REQUIRED COMPONENTS Interpreter)
    add_test(NAME test_compose
            COMMAND "${Python3_EXECUTABLE}" -m unittest discover -s "${LiaraLauncher_SOURCE_DIR}/../scripts/tests" -v)
    set_tests_properties(test_compose PROPERTIES
            LABELS "unit" TIMEOUT 120
            ENVIRONMENT "LIARA_ABI_ORACLE=$<TARGET_FILE:liara_abi_oracle>;PYTHONDONTWRITEBYTECODE=1")
endif()
