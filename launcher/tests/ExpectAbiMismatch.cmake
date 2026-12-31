# Runs the launcher built against the stub modules and checks how it refuses. A script rather than CTest properties,
# because the exit code and the output both have to be right, and CTest ignores the first once it is given a pattern for
# the second.
cmake_minimum_required(VERSION 3.29)

execute_process(COMMAND "${LAUNCHER}" --smoke
        RESULT_VARIABLE code
        OUTPUT_VARIABLE output
        ERROR_VARIABLE output)
message("${output}")

# 1 is the launcher's refusal; 3 is a stub that was called; anything else is a crash.
if(NOT code EQUAL 1)
    message(SEND_ERROR "Expected exit code 1, got: ${code}")
endif()

if(MODE STREQUAL "runtime")
    set(loading "Modules resolved at run time\\.")
else()
    set(loading "Modules linked at build time\\.")
endif()

# The compatible modules are still reported: one run names everything there is to fix.
foreach(expected IN ITEMS
        "${loading}"
        "Error: Core 1\\.2\\.3 targets ABI [0-9]+\\.0\\.0, which is not compatible with ABI [0-9]+\\."
        "Platform 1\\.2\\.3 is available and compatible"
        "Renderer 1\\.2\\.3 is available and compatible"
        "Required modules are not available or compatible")
    if(NOT output MATCHES "${expected}")
        message(SEND_ERROR "The output does not match: ${expected}")
    endif()
endforeach()
