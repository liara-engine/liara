/**
 * @file ModuleStub.cpp
 * @brief A module that describes itself and does nothing else, for the launcher's ABI mismatch test.
 *
 * Compiled once per module (launcher/tests/CMakeLists.txt), under the real module's entry point names. `info` answers;
 * every other entry point says it was called and ends the process with exit code 3, so a launcher that gets past a
 * failed negotiation cannot go unnoticed. The entry points come from the ABI's own X-macro lists, which keeps the stub
 * complete when one is added.
 */

#include <liara/abi_version.h>
#include <liara/modules.h>
#include <liara/version.h>

#include <cstdint>
#include <cstdlib>
#include <iostream>
#include <string>
#include <string_view>

#ifdef LIARA_STUB_CORE
    #include <liara/core/core_functions.h>
#elif defined(LIARA_STUB_PLATFORM)
    #include <liara/platform/platform_functions.h>
#elif defined(LIARA_STUB_RENDERER)
    #include <liara/renderer/renderer_functions.h>
#else
    #error "Define which module this stub stands for"
#endif

namespace
{
    /** The ABI this stub claims: the one being built, or the next major when the build asks for a mismatch. */
    constexpr bool NEXT_MAJOR = LIARA_STUB_NEXT_MAJOR != 0;
    constexpr uint32_t ABI_VERSION =
        NEXT_MAJOR ? LIARA_MAKE_VERSION_UNSAFE(LIARA_ABI_VERSION_MAJOR + 1, 0, 0) : LIARA_ABI_VERSION;
    constexpr uint32_t ABI_PRERELEASE = NEXT_MAJOR ? 0 : LIARA_ABI_VERSION_PRERELEASE;

    /** @brief The same version as text, borrowed for the life of the process like a real module's. */
    const char* AbiVersionString() {
        static const std::string TEXT =
            NEXT_MAJOR ? std::to_string(LIARA_ABI_VERSION_MAJOR + 1) + ".0.0" : LIARA_ABI_VERSION_STR;
        return TEXT.c_str();
    }

    /** @brief The body of every entry point but `info`: reaching one is the failure the test looks for. */
    template<typename Result>
    struct Entry
    {
        static Result Call(const std::string_view name) {
            std::cout << "Stub: " << name << " was called.\n" << std::flush;
            std::_Exit(3);
        }
    };

    /** @brief The body of `info`, the one entry point of a module that returns a module description. */
    template<>
    struct Entry<const liara_module_info_t*>
    {
        static const liara_module_info_t* Call(std::string_view /*name*/) {
            static const liara_module_info_t INFO {
                .struct_version = LIARA_MODULE_INFO_VERSION,
                .abi_version = ABI_VERSION,
                .module_version = LIARA_MAKE_VERSION_UNSAFE(1, 2, 3),
                .abi_prerelease = ABI_PRERELEASE,
                .module_name = LIARA_STUB_NAME,
                .abi_version_str = AbiVersionString(),
                .module_version_str = "1.2.3",
            };
            return &INFO;
        }
    };
}  // namespace

// NOLINTBEGIN(cppcoreguidelines-macro-usage, bugprone-macro-parentheses, readability-identifier-naming)
#define LIARA_STUB_ENTRY(prefix, suffix, returnType, parameters) \
    returnType prefix##_##suffix parameters { return Entry<returnType>::Call(#prefix "_" #suffix); }

#ifdef LIARA_STUB_CORE
LIARA_CORE_FUNCTIONS(LIARA_STUB_ENTRY, liara_core)
#elif defined(LIARA_STUB_PLATFORM)
LIARA_PLATFORM_FUNCTIONS(LIARA_STUB_ENTRY, liara_platform)
#elif defined(LIARA_STUB_RENDERER)
LIARA_RENDERER_FUNCTIONS(LIARA_STUB_ENTRY, liara_renderer)
#endif
// NOLINTEND(cppcoreguidelines-macro-usage, bugprone-macro-parentheses, readability-identifier-naming)
