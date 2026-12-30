find_package(doctest CONFIG REQUIRED)

# The fixed step alone: pure computation, no module, no clock, so `unit`, and it runs in CI.
add_executable(test_framework_fixed_step_cxx
        test_framework_fixed_step_cxx.cpp
        test_framework_fixed_step_minmax_cxx.cpp)
liara_configure_target(test_framework_fixed_step_cxx)
target_link_libraries(test_framework_fixed_step_cxx PRIVATE
        Liara::Framework
        doctest::doctest)
add_test(NAME test_framework_fixed_step_cxx COMMAND test_framework_fixed_step_cxx)
set_tests_properties(test_framework_fixed_step_cxx PROPERTIES LABELS "unit")

# The negotiation alone, on module descriptions the test writes itself: no module is loaded.
add_executable(test_framework_modules_cxx test_framework_modules_cxx.cpp)
liara_configure_target(test_framework_modules_cxx)
target_link_libraries(test_framework_modules_cxx PRIVATE
        Liara::Framework
        doctest::doctest)
add_test(NAME test_framework_modules_cxx COMMAND test_framework_modules_cxx)
set_tests_properties(test_framework_modules_cxx PROPERTIES LABELS "unit")
