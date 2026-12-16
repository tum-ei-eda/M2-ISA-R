"""Execute both translation stages of ETISS loops (#143 and #150)."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from m2isar.metamodel import load_model
from m2isar.metamodel.utils.expr_preprocessor import process_instructions
from m2isar.transforms.lower_loops import lower_loops
from m2isar.transforms.merge_always_blocks import merge_always_blocks
from m2isar.backends.etiss.instruction_transform import InstructionTransformVisitor
from m2isar.backends.etiss.instruction_utils import TransformerContext

SOURCE = """Core LoopCoverage {
    architectural_state {
        unsigned int XLEN = 32;
        register unsigned<32> X[32] [[is_main_reg]];
        register unsigned<32> PC [[is_pc]];
        extern unsigned<8> MEM[0x10000] [[is_main_mem]];
    }
    always {
        pc_inc { PC = PC + 4; }
    }
    instructions {
        DOTP {
            encoding: 7'b0000000 :: rs2[4:0] :: rs1[4:0] :: 3'b000 :: rd[4:0] :: 7'b0001011;
            behavior: {
                X[rd] = 0;
                for (int i = 0; i < 32; i += 8) {
                    X[rd] += (unsigned<32>)X[rs1][i+7:i] * (unsigned<32>)X[rs2][i+7:i];
                }
            }
        }
    }
}
"""
TYPES = '#include <cstdint>\n' + ''.join(
    f'using etiss_{kind}{bits} = {kind}{bits}_t;\n'
    for kind in ('int', 'uint') for bits in (8, 16, 32, 64))

BIT_SCAN = """
if (rd != 0) {{
    unsigned<6> result = {initial};
    unsigned<6> i = 0;
    while (i < 32) {{
        {step}
        i = (unsigned<6>)(i + 1);
    }}
    X[rd] = result;
}}
"""


class LoopCoverageTests(unittest.TestCase):
    def run_checked(self, args, cwd, timeout=30):
        result = subprocess.run(list(map(str, args)), cwd=cwd, capture_output=True,
                                text=True, timeout=timeout)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def parse(self, root, body=None):
        text = SOURCE
        if body:
            start = text.index('                for (int i')
            end = text.index('\n            }', start)
            text = text[:start] + body + text[end:]
        source = root / 'LoopCoverage.core_desc'
        source.write_text(text)
        self.run_checked([sys.executable, '-m', 'm2isar.frontends.coredsl2.parser', source], Path.cwd())
        saved = root / 'gen_model' / 'LoopCoverage.m2isarmodel'
        return load_model(saved), saved

    @unittest.skipUnless(shutil.which('g++'), 'g++ required for two-stage execution')
    def test_translator_and_emitted_loop_execute_with_and_without_coverage(self):
        # The first case is the reported static iterator with runtime slices.
        # Others guard runtime loop control, continue, nesting and post-tests.
        loops = [
            (None, 70),
            ('for(int i=0;i<32;i+=8){if(i==8)continue;'
             'X[rd]+=(unsigned<32>)X[rs1][i+7:i]*(unsigned<32>)X[rs2][i+7:i];}', 58),
            ('for(int i=0;i<4;i+=1){if(X[rs1]==0)continue;X[rd]+=1;}', 4),
            ('for(int i=0;i<4;i+=1){if(i==2)break;X[rd]+=1;}', 2),
            ('for(int i=0;i<4;i+=1)X[rd]+=1;', 4),
            ('for(int i=0;(i<4)?256:0;i+=1){if(i==4)break;X[rd]+=1;}', 4),
            ('for(int i=0;i<4;i+=1){for(int j=0;j<2;j+=1){X[rd]+=1;}}', 8),
            ('int i=0;do{X[rd]+=1;i+=1;}while(i<4);', 4),
            ('int i=0;while(i<4){X[rd]+=1;i+=1;}', 4),
            ('int i=0;while(i<16){int j=i;if((X[rs1]>>j)&1) X[rd]+=1;i+=1;}', 2),
        ]
        cases = [(body, {0x04030201: expected}) for body, expected in loops]
        # CORE-V FL1, FF1 and CNT share the same six-bit loop index. Reuse
        # each emitted instruction across inputs to catch frozen shift counts.
        cases.extend([
            (BIT_SCAN.format(initial=32, step='if (((X[rs1] >> i) & 1) != 0) { result = i; }'),
             {0x04030201: 26, 0: 32, 0x80000000: 31, 0x1208: 12}),
            (BIT_SCAN.format(initial=32, step='if ((result == 32) && (((X[rs1] >> i) & 1) != 0)) { result = i; }'),
             {0x04030201: 0, 0: 32, 0x80000000: 31, 0x1208: 3}),
            (BIT_SCAN.format(initial=0, step='result = (unsigned<6>)(result + ((X[rs1] >> i) & 1));'),
             {0x04030201: 5, 0: 0, 0x80000000: 1, 0x1208: 3}),
        ])
        for body, vectors in cases:
            for coverage in (False, True):
                with self.subTest(body=body, coverage=coverage), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    model, _ = self.parse(root, body)
                    source_instruction = next(i for i in model.cores['LoopCoverage'].instructions.values()
                                              if i.name == 'DOTP')
                    counters = ''
                    if coverage and body is None:
                        loop = source_instruction.operation.statements[0].statements[1]
                        counters = (f'if (counts[{loop.cond.line_info.id}] != 5'
                                    f' || counts[{loop.body.line_info.id}] != 4) return 1;')
                    merge_always_blocks(model)
                    lower_loops(model)
                    core = model.cores['LoopCoverage']
                    process_instructions(core)
                    instruction = next(i for i in core.instructions.values() if i.name == 'DOTP')
                    context = TransformerContext(core.parameters, core.memories, core.memory_aliases,
                        core.register_banks, core.register_aliases, instruction.fields,
                        instruction.attributes, core.functions, 32, 32, core.name, True,
                        core.intrinsics, coverage)
                    output = InstructionTransformVisitor().generate(instruction.operation, context)
                    output.format(ARCH_NAME=core.name)
                    translator = root / 'translator.cpp'
                    translator.write_text(TYPES + '''
#include <iostream>
#include <string>
struct Part { std::string text; std::string& code(){return text;} };
int main(){Part cp;struct {uint64_t current_address_=0;} ic;
unsigned rd=3,rs1=1,rs2=2;
''' + output.initial_required + '\nstd::cout << cp.text;}')
                    self.run_checked(['g++', '-std=c++14', translator, '-o', root / 'translator'], root)
                    emitted = self.run_checked([root / 'translator'], root, timeout=3)
                    # Counters execute in the emitted code, rather than in the translator.
                    runtime = root / 'runtime.cpp'
                    runtime.write_text(TYPES + '''
#include <cstdarg>
#include <cstdlib>
#include <iostream>
#include <map>
std::map<int,int> counts;
void etiss_coverage_count(int n,...){va_list args;va_start(args,n);
while(n--)++counts[va_arg(args,int)];va_end(args);}
struct LoopCoverage{uint32_t X[32]={};uint64_t instructionPointer=0,nextPc=0;};
int main(int argc, char **argv){LoopCoverage state;auto cpu=&state;
state.X[1]=std::strtoul(argv[1],nullptr,10);state.X[2]=0x08070605;
''' + emitted + '\n' + counters + '\nstd::cout << state.X[3];}')
                    self.run_checked(['g++', '-std=c++14', runtime, '-o', root / 'runtime'], root)
                    for value, expected in vectors.items():
                        with self.subTest(rs1=hex(value)):
                            actual = self.run_checked([root / 'runtime', value], root, timeout=3)
                            self.assertEqual(int(actual), expected)
