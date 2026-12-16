"""Regression checks for generated ETISS architecture code."""

from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest

from mako.template import Template


class FloatRegisterAccessTest(unittest.TestCase):
    def test_float_access_uses_its_own_register_layout(self):
        compiler = shutil.which("g++") or shutil.which("clang++")
        if compiler is None:
            self.skipTest("A C++ compiler is required for the generated-code regression")
        template = Path(__file__).resolve().parents[1] / "m2isar/backends/etiss/templates/etiss_arch_specific_h.mako"
        for main_pointer in (False, True):
            for float_pointer in (False, True):
                with self.subTest(main_pointer=main_pointer, float_pointer=float_pointer):
                    def register(name, size, pointer):
                        return SimpleNamespace(name=name, children=[object()] if pointer else [],
                                               ty=SimpleNamespace(element_type=SimpleNamespace(size=size)))
                    generated = Template(filename=str(template)).render(
                        start_time="test", core_name="Guard",
                        main_reg=register("X", 32, main_pointer),
                        float_reg=register("F", 64, float_pointer),
                        vector_reg=None, csr_reg=None,
                    )
                    start = generated.index("    virtual uint64_t _read", generated.index("class FloatRegField_"))
                    end = generated.index("\n};", start)
                    methods = generated[start:end]
                    source = r'''
#include <cassert>
#include <cstddef>
#include <cstdint>
using etiss_uint64 = uint64_t;
namespace etiss {
enum Severity { VERBOSE };
template<typename... Args> void log(Severity, Args...) {}
}
'''
                    source += "struct Guard { etiss_uint64 " + ("*" if float_pointer else "") + "F[1]; };\n"
                    source += r'''
struct Access {
    struct { void *structure_; } parent_;
    unsigned gprid_ = 0;
    size_t bitwidth_ = 64;
    const char *name_ = "F0";
'''
                    source += methods + "\n};\nint main() {\n"
                    source += "etiss_uint64 value = 0; Guard state = {{&value}};\n" if float_pointer else "Guard state = {{0}};\n"
                    source += r'''
Access access;
access.parent_.structure_ = &state;
const uint64_t expected = UINT64_C(0xfedcba9876543210);
access._write(expected, 0);
assert(access._read(0) == expected);
'''
                    source += "assert(value == expected);\n" if float_pointer else "assert(state.F[0] == expected);\n"
                    source += "}\n"
                    with tempfile.TemporaryDirectory() as directory:
                        cpp, executable = Path(directory) / "access.cpp", Path(directory) / "access"
                        cpp.write_text(source)
                        subprocess.run([compiler, "-std=c++11", "-Wall", "-Wextra", "-Werror",
                                        str(cpp), "-o", str(executable)], check=True, capture_output=True)
                        subprocess.run([str(executable)], check=True, capture_output=True)


class InvalidInstructionCallbacksTest(unittest.TestCase):
    def test_generated_registration_handles_missing_widths(self):
        compiler = shutil.which("g++") or shutil.which("clang++")
        if compiler is None:
            self.skipTest("A C++ compiler is required for the generated-code regression")
        template = Path(__file__).resolve().parents[1] / "m2isar/backends/etiss/templates/etiss_arch_specific_cpp.mako"
        generated = Template(filename=str(template)).render(
            start_time="test", core_name="Guard", error_fn=None, fill_jit_extensions="",
            fill_length_updater="", fill_endianess_compensation="", virtualstruct_regs=None,
            main_reg=SimpleNamespace(ty=SimpleNamespace(element_type=SimpleNamespace(size=32))),
            irq_en_reg=None, irq_pending_reg=None, global_irq_en_reg=None,
            global_irq_en_mask=None,
            error_callbacks={16: "[]() {}", 32: "[]() {}", 64: "[]() {}"},
        )
        start = generated.index("void GuardArch::initInstrSet(")
        end = generated.index("\n/**", start)
        registration = generated[start:end]
        # Compile the actual generated method against the small ETISS API surface
        # it uses, then exercise missing and present sets. No text substitution.
        source = r'''
#include <cassert>
#include <iostream>
#include <map>
#include <string>
namespace etiss {
enum Severity { FATALERROR };
void log(Severity, const char *) { assert(false); }
namespace instr {
struct Invalid {
    unsigned callbacks = 0;
    template<typename Callback> void addCallback(Callback, int) { ++callbacks; }
};
struct InstructionSet {
    Invalid invalid;
    Invalid &getInvalid() { return invalid; }
};
struct VariableInstructionSet {
    std::map<unsigned, InstructionSet> sets;
    std::map<unsigned, unsigned> lookups;
    InstructionSet *get(unsigned width) {
        ++lookups[width];
        auto found = sets.find(width);
        return found == sets.end() ? nullptr : &found->second;
    }
};
struct ModedInstructionSet {
    VariableInstructionSet variable;
    explicit ModedInstructionSet(const char *) {}
    VariableInstructionSet *get(unsigned mode) { assert(mode == 1); return &variable; }
    void compile() {}
    std::string print() { return ""; }
};
}}
struct ISA {
    void addTo(etiss::instr::ModedInstructionSet &, bool &ok) const { ok = true; }
} GuardISA;
struct GuardArch {
    void initInstrSet(etiss::instr::ModedInstructionSet &) const;
};
'''
        source += registration
        source += r'''
int main() {
    for (unsigned available : {2u, 3u, 5u, 7u}) {
        etiss::instr::ModedInstructionSet mis("test");
        unsigned widths[] = {16, 32, 64};
        for (unsigned i = 0; i < 3; ++i)
            if (available & (1u << i)) mis.variable.sets[widths[i]];
        GuardArch().initInstrSet(mis);
        for (unsigned width : widths) {
            assert(mis.variable.lookups[width] == 1);
            auto found = mis.variable.sets.find(width);
            if (found != mis.variable.sets.end()) assert(found->second.invalid.callbacks == 1);
        }
    }
}
'''
        with tempfile.TemporaryDirectory() as directory:
            cpp, executable = Path(directory) / "callbacks.cpp", Path(directory) / "callbacks"
            cpp.write_text(source)
            subprocess.run([compiler, "-std=c++11", "-Wall", "-Wextra", "-Werror",
                            str(cpp), "-o", str(executable)], check=True, capture_output=True)
            subprocess.run([str(executable)], check=True, capture_output=True)


if __name__ == "__main__":
    unittest.main()
