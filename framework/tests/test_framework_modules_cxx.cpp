// NOLINTBEGIN(readability-identifier-naming)
#define DOCTEST_CONFIG_IMPLEMENT_WITH_MAIN
#include <liara/abi_version.h>
#include <liara/framework/Modules.h>
#include <liara/modules.h>
#include <liara/version.h>

#include <sstream>
#include <string>

#include <doctest/doctest.h>

namespace
{
    /** A module that reports the ABI this test was built against, alpha number included. */
    constexpr liara_module_info_t CURRENT {
        .struct_version = LIARA_MODULE_INFO_VERSION,
        .abi_version = LIARA_ABI_VERSION,
        .module_version = LIARA_MAKE_VERSION_UNSAFE(1, 0, 0),
        .abi_prerelease = LIARA_ABI_VERSION_PRERELEASE,
        .module_name = "Current",
        .abi_version_str = LIARA_ABI_VERSION_STR,
        .module_version_str = "1.0.0",
    };

    /** The same version word, one alpha later. */
    constexpr liara_module_info_t NextAlpha() {
        liara_module_info_t info = CURRENT;
        info.abi_prerelease += 1U;
        info.module_name = "NextAlpha";
        return info;
    }
}  // namespace

TEST_CASE("ModulesAreCompatible - accepts a module built against this very ABI") {
    std::ostringstream out;
    CHECK(Liara::Framework::ModulesAreCompatible({&CURRENT}, out));
}

TEST_CASE("ModulesAreCompatible - refuses another alpha of the same version") {
    constexpr liara_module_info_t other = NextAlpha();
    std::ostringstream out;

    CHECK_FALSE(Liara::Framework::ModulesAreCompatible({&other, &CURRENT}, out));
    CHECK(out.str().find("Error: NextAlpha") != std::string::npos);
    CHECK(out.str().find("Current 1.0.0 is available") != std::string::npos);
}

TEST_CASE("ModulesAreCompatible - a null description is a failure") {
    std::ostringstream out;
    CHECK_FALSE(Liara::Framework::ModulesAreCompatible({nullptr}, out));
}

// NOLINTEND(readability-identifier-naming)
